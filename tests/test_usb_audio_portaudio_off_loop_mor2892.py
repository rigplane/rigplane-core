"""MOR-2892 — PortAudio calls reachable from the web server stay off the loop.

Stand incident (2026-09-28, IC-7300 on mini .77): a pending macOS
microphone-permission prompt (TCC) blocked ``Pa_IsFormatSupported`` — the RX
relay's format probe — ON the event-loop thread. The whole server froze
(HTTP, WebSockets, PTT release, watchdogs) and only SIGKILL ended it.
MOR-1438 had already moved the stream OPEN off the loop; the format probe
and the stop/close paths were still synchronous on it.

``UsbAudioDriver`` now runs the format probe (``check_sample_rate``), device
enumeration, and stream stop/close off the loop through the same driver-owned
worker pool, bounded by ``capture_open_timeout``. On exceeding the bound the
audio request fails with an operator-readable warning (a microphone
permission prompt may be pending on the computer running RigPlane) and the
server keeps answering HTTP and WebSockets.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
from rigplane.audio._usb_raw_windows import RawWindows
from rigplane.audio.usb_driver import (
    AudioCaptureOpenTimeoutError,
    UsbAudioDriver,
    bounded_portaudio_pool,
)

from _portaudio_pool_helpers import drain_pool
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock

_LOGGER_NAME = "rigplane.audio.usb_driver"
# Tiny relative to the production default — keeps this suite fast while
# still exercising the real asyncio.wait()-based bound.
_TEST_TIMEOUT_S = 0.05


def _fake_devices() -> list[AudioDeviceInfo]:
    return [
        AudioDeviceInfo(
            id=AudioDeviceId(1),
            name="USB Audio CODEC",
            input_channels=1,
            output_channels=1,
            default_samplerate=48_000,
            is_default_input=True,
            is_default_output=True,
        ),
    ]


def _make_driver(
    capture_open_timeout: float = _TEST_TIMEOUT_S,
    monotonic=None,
) -> tuple[UsbAudioDriver, FakeAudioBackend]:
    backend = FakeAudioBackend(_fake_devices())
    kwargs = {}
    if monotonic is not None:
        kwargs["monotonic"] = monotonic
    driver = UsbAudioDriver(
        backend=backend, capture_open_timeout=capture_open_timeout, **kwargs
    )
    return driver, backend


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _LOGGER_NAME and r.levelno >= logging.WARNING
    ]


@pytest.fixture(autouse=True)
def _no_coreaudio_uid_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the fake-backend paths off real CoreAudio (macOS test hosts).

    ``_devices_from_backend`` enriches devices via ``_get_uid_map()`` — on
    a macOS test host that is a REAL CoreAudio mach call whose latency is
    unrelated to what these tests measure, and since MOR-2892 it runs
    inside the bounded (here 0.05 s) enumeration window, turning host
    jitter into flaky "device enumeration" timeouts. Neutralize it.
    """
    monkeypatch.setattr("rigplane.audio.usb_driver._get_uid_map", lambda: {})


class _Ticker:
    """Counts event-loop ticks while the PortAudio call under test is stuck."""

    def __init__(self) -> None:
        self.progressed = 0
        self._stop = asyncio.Event()

    async def run(self) -> None:
        while not self._stop.is_set():
            self.progressed += 1
            await asyncio.sleep(0.005)

    def start(self) -> asyncio.Task[None]:
        return asyncio.create_task(self.run())

    async def stop(self) -> None:
        self._stop.set()
        # Give the just-started task a chance to have ticked at least once
        # even on a loaded runner, so the ``progressed`` read is stable.
        await asyncio.sleep(0)


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_probe_timeout_keeps_loop_free_and_fails_request(
    clock: VirtualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """A stuck format probe must not stall other coroutines on the loop."""
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    gate = threading.Event()
    entered = threading.Event()

    def stuck_probe() -> None:
        entered.set()
        gate.wait()  # blocks a WORKER thread, never the loop

    driver, backend = _make_driver(monotonic=clock)
    backend.block_probe = stuck_probe
    before = bounded_portaudio_pool.inflight

    ticker = _Ticker()
    ticker_task = ticker.start()
    start_task = asyncio.create_task(driver.start_rx(lambda _frame: None))
    try:
        await await_until(
            entered.is_set,
            timeout=5.0,
            description="stuck probe to reach the gate",
        )
        started = clock()
        await clock.elapse(_TEST_TIMEOUT_S - 0.02)
        assert not start_task.done(), "audio request must not fail before the bound"
        await clock.elapse(0.02)
        with pytest.raises(AudioCaptureOpenTimeoutError):
            await start_task
        elapsed = clock() - started
    finally:
        await ticker.stop()
        await clock.elapse(0.01)
        await ticker_task
        gate.set()  # release the stuck background probe so the worker exits
        await await_until(
            lambda: bounded_portaudio_pool.inflight == before,
            timeout=5.0,
            description="abandoned probe worker to drain",
        )
        await drain_pool()

    assert ticker.progressed >= 3, (
        "event loop should keep making progress while the probe is stuck"
    )
    assert elapsed < 0.5, "audio request must fail within the bound (plus margin)"
    assert driver.rx_running is False

    warnings = _warnings(caplog)
    assert len(warnings) == 1, "exactly one actionable warning on timeout"
    message = warnings[0].getMessage()
    assert "PortAudio operation" in message
    assert "microphone" in message.lower(), (
        f"operator-readable reason expected, got: {message!r}"
    )
    assert "RigPlane" in message


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_probe_runs_off_loop_thread(clock: VirtualClock) -> None:
    """The format probe itself must execute on a non-loop thread.

    Direct thread-identity proof — moving the probe back onto the loop
    (the MOR-2892 mutation) turns this red immediately.
    """
    driver, backend = _make_driver(capture_open_timeout=1.0, monotonic=clock)
    ident: dict[str, int] = {}
    released = threading.Event()

    def _record_thread() -> None:
        ident["thread"] = threading.get_ident()
        released.set()

    backend.block_probe = _record_thread
    await driver.start_rx(lambda _frame: None)

    await await_until(
        released.is_set,
        timeout=5.0,
        description="probe worker to record its thread",
    )
    assert ident["thread"] != threading.get_ident(), (
        "format probe must run off the event-loop thread"
    )
    assert driver.rx_running is True
    await driver.stop_rx()


@pytest.mark.parametrize("abandon", ["timeout", "cancel", "cancel_wrapper"])
@pytest.mark.parametrize("late_failure", [False, True])
@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_abandoned_probe_logs_actual_native_terminal_with_same_id(
    clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    abandon: str,
    late_failure: bool,
) -> None:
    from rigplane.audio import usb_driver

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    cancel = abandon == "cancel"
    cancel_wrapper = abandon == "cancel_wrapper"
    pool = usb_driver._BoundedPortAudioPool()
    submitted: list[asyncio.Future] = []
    submit = pool.submit_tracked

    def record_submission(fn):
        future = submit(fn)
        submitted.append(future)
        return future

    monkeypatch.setattr(pool, "submit_tracked", record_submission)
    backend = FakeAudioBackend(_fake_devices())
    entered, release = threading.Event(), threading.Event()
    private = "/private/device-name/secret-description"

    def blocked_probe() -> None:
        entered.set()
        assert release.wait(5)
        if late_failure:
            raise RuntimeError(private)

    def lifecycle() -> list[logging.LogRecord]:
        return [
            record
            for record in caplog.records
            if record.name == _LOGGER_NAME
            and record.levelno == logging.INFO
            and record.msg.startswith("usb-audio: PortAudio operation ")
        ]

    backend.block_probe = blocked_probe
    attempt = asyncio.create_task(
        pool.run_bounded(
            lambda: backend.check_sample_rate(AudioDeviceId(1), 48_000),
            what=private,
            direction=private,
            timeout=2.0 if cancel or cancel_wrapper else _TEST_TIMEOUT_S,
        )
    )
    try:
        await await_until(
            entered.is_set,
            timeout=5.0,
            description="abandoned probe to reach the gate",
        )
        if cancel or cancel_wrapper:
            if cancel_wrapper:
                submitted[0].cancel()
            else:
                attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        else:
            await clock.elapse(_TEST_TIMEOUT_S)
            with pytest.raises(AudioCaptureOpenTimeoutError):
                await attempt

        pending = lifecycle()
        assert len(pending) == 1
        operation_id, caller_state, native_state = pending[0].args
        assert isinstance(operation_id, int) and operation_id > 0
        assert caller_state == (
            "cancelled" if cancel or cancel_wrapper else "timed_out"
        )
        assert native_state == "pending"
        if not cancel_wrapper:
            assert pool.inflight == 1
        await asyncio.sleep(0)
        assert lifecycle() == pending

        release.set()
        await await_until(
            lambda: pool.inflight == 0 and len(lifecycle()) >= 2,
            timeout=5.0,
            description="abandoned probe worker to report its terminal state",
        )
        records = lifecycle()
        assert len(records) == 2
        assert records[1].args == (
            operation_id,
            caller_state,
            "failed" if late_failure else "completed",
        )
        for record in records:
            assert record.exc_info is None
        assert all(
            private not in record.getMessage()
            for record in caplog.records
            if record.name == _LOGGER_NAME
        )
    finally:
        release.set()
        if not attempt.done():
            attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        pool._executor.shutdown(wait=True)


@pytest.mark.timeout(10)
async def test_ordinary_probe_success_does_not_log_lifecycle_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from rigplane.audio import usb_driver

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    pool = usb_driver._BoundedPortAudioPool()
    backend = FakeAudioBackend(_fake_devices())
    try:
        assert await pool.run_bounded(
            lambda: backend.check_sample_rate(AudioDeviceId(1), 48_000),
            what="format probe",
            direction="rx",
            timeout=1.0,
        )
        await asyncio.sleep(0)
        assert not [
            record
            for record in caplog.records
            if record.name == _LOGGER_NAME and record.levelno >= logging.INFO
        ]
    finally:
        pool._executor.shutdown(wait=True)


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_abandoned_probe_ids_are_distinct_across_pools(
    clock: VirtualClock, caplog: pytest.LogCaptureFixture
) -> None:
    from rigplane.audio import usb_driver

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    pools = [usb_driver._BoundedPortAudioPool() for _ in range(2)]
    backends = [FakeAudioBackend(_fake_devices()) for _ in pools]
    release = threading.Event()
    for backend in backends:
        backend.block_probe = lambda: release.wait(5)
    try:
        for pool, backend in zip(pools, backends, strict=True):
            attempt = asyncio.create_task(
                pool.run_bounded(
                    lambda backend=backend: backend.check_sample_rate(
                        AudioDeviceId(1), 48_000
                    ),
                    what="format probe",
                    direction="rx",
                    timeout=_TEST_TIMEOUT_S,
                )
            )
            await clock.elapse(_TEST_TIMEOUT_S)
            with pytest.raises(AudioCaptureOpenTimeoutError):
                await attempt
        records = [
            record
            for record in caplog.records
            if record.name == _LOGGER_NAME
            and record.levelno == logging.INFO
            and record.msg.startswith("usb-audio: PortAudio operation ")
        ]
        assert len(records) == 2
        assert records[0].args[0] != records[1].args[0]
    finally:
        release.set()
        for pool in pools:
            pool._executor.shutdown(wait=True)


class _RaisingAudioHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise RuntimeError("observation failed")


@pytest.mark.parametrize("cancel", [False, True])
@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_logging_failure_preserves_abandoned_probe_caller_outcome(
    clock: VirtualClock, cancel: bool
) -> None:
    from rigplane.audio import usb_driver

    pool = usb_driver._BoundedPortAudioPool()
    backend = FakeAudioBackend(_fake_devices())
    entered, release = threading.Event(), threading.Event()

    def blocked_probe() -> None:
        entered.set()
        assert release.wait(5)

    backend.block_probe = blocked_probe
    owned_logger = logging.getLogger(_LOGGER_NAME)
    handler = _RaisingAudioHandler()
    previous_level = owned_logger.level
    owned_logger.setLevel(logging.INFO)
    owned_logger.addHandler(handler)
    attempt = asyncio.create_task(
        pool.run_bounded(
            lambda: backend.check_sample_rate(AudioDeviceId(1), 48_000),
            what="format probe",
            direction="rx",
            timeout=2.0 if cancel else _TEST_TIMEOUT_S,
        )
    )
    try:
        await await_until(
            entered.is_set,
            timeout=5.0,
            description="abandoned probe to reach the gate",
        )
        if cancel:
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        else:
            await clock.elapse(_TEST_TIMEOUT_S)
            with pytest.raises(AudioCaptureOpenTimeoutError, match="RX format probe"):
                await attempt
    finally:
        release.set()
        if not attempt.done():
            attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        pool._executor.shutdown(wait=True)
        owned_logger.removeHandler(handler)
        owned_logger.setLevel(previous_level)


@pytest.mark.parametrize("closed_first", [False, True])
@pytest.mark.parametrize("late_failure", [False, True])
@pytest.mark.parametrize("broken_logging", [False, True])
def test_native_terminal_survives_owner_loop_shutdown(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    closed_first: bool,
    late_failure: bool,
    broken_logging: bool,
) -> None:
    from rigplane.audio import usb_driver

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    pool = usb_driver._BoundedPortAudioPool()
    backend = FakeAudioBackend(_fake_devices())
    submitted = []
    native_future = Future()

    def deferred_submit(fn, *args):
        submitted.append(lambda: fn(*args))
        return native_future

    monkeypatch.setattr(pool._executor, "submit", deferred_submit)
    private = "/private/native-failure"
    if late_failure:

        def fail_probe() -> None:
            raise RuntimeError(private)

        backend.block_probe = fail_probe
    loop = asyncio.new_event_loop()
    owned_logger = logging.getLogger(_LOGGER_NAME)
    handler = _RaisingAudioHandler()
    try:
        with pytest.raises(AudioCaptureOpenTimeoutError):
            loop.run_until_complete(
                pool.run_bounded(
                    lambda: backend.check_sample_rate(AudioDeviceId(1), 48_000),
                    what="format probe",
                    direction="rx",
                    timeout=0,
                )
            )
        if closed_first:
            loop.close()
        if broken_logging:
            owned_logger.addHandler(handler)
        if late_failure:
            with pytest.raises(RuntimeError, match=private):
                submitted[0]()
        else:
            assert submitted[0]() is True
        loop.close()
        records = [
            record
            for record in caplog.records
            if record.name == _LOGGER_NAME
            and record.levelno == logging.INFO
            and record.msg.startswith("usb-audio: PortAudio operation ")
        ]
        assert records[0].args[1:] == ("timed_out", "pending")
        if broken_logging:
            assert len(records) == 1
        else:
            assert len(records) == 2
            assert records[1].args == (
                records[0].args[0],
                "timed_out",
                "failed" if late_failure else "completed",
            )
    finally:
        owned_logger.removeHandler(handler)
        loop.close()
        pool._executor.shutdown(wait=True)


async def test_saturated_probe_warning_is_safe_and_observational(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rigplane.audio import usb_driver

    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    pool = usb_driver._BoundedPortAudioPool()
    monkeypatch.setattr(pool, "inflight", usb_driver._CAPTURE_OPEN_MAX_WORKERS)
    private = "/private/device-description"
    owned_logger = logging.getLogger(_LOGGER_NAME)
    handler = _RaisingAudioHandler()
    try:
        for broken_logging in (False, True):
            if broken_logging:
                owned_logger.addHandler(handler)
            with pytest.raises(AudioCaptureOpenTimeoutError, match="pool saturated"):
                await pool.run_bounded(
                    lambda: None, what=private, direction=private, timeout=0
                )
        assert all(
            private not in record.getMessage()
            for record in caplog.records
            if record.name == _LOGGER_NAME
        )
    finally:
        owned_logger.removeHandler(handler)
        pool._executor.shutdown(wait=True)


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_probe_timeout_keeps_http_and_ws_answering(
    clock: VirtualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Acceptance: while the probe is stuck, HTTP and a WebSocket ping still
    get answers on the same event loop, and the audio request fails within
    the bound."""
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    gate = threading.Event()
    entered = threading.Event()

    def stuck_probe() -> None:
        entered.set()
        gate.wait()

    driver, backend = _make_driver(monotonic=clock)
    backend.block_probe = stuck_probe
    before = bounded_portaudio_pool.inflight

    async def _http_ping(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _ws_holder(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # Ping/pong is handled by the protocol layer; just hold the socket.
        async for _msg in ws:
            pass
        return ws

    app = web.Application()
    app.router.add_get("/api/v1/ping", _http_ping)
    app.router.add_get("/api/v1/ws", _ws_holder)
    server = TestServer(app)
    await server.start_server()
    session = ClientSession()
    ws = await session.ws_connect(str(server.make_url("/api/v1/ws")), autoping=False)
    try:
        start_task = asyncio.create_task(driver.start_rx(lambda _frame: None))
        await await_until(
            entered.is_set,
            timeout=5.0,
            description="stuck probe to reach the gate",
        )

        resp = await session.get(str(server.make_url("/api/v1/ping")))
        assert resp.status == 200
        await resp.release()

        await ws.ping()
        pong_task = asyncio.create_task(ws.receive())
        await await_until(
            pong_task.done,
            timeout=5.0,
            description="websocket PONG to arrive",
        )
        pong = pong_task.result()
        assert pong.type == WSMsgType.PONG

        await clock.elapse(_TEST_TIMEOUT_S)
        with pytest.raises(AudioCaptureOpenTimeoutError):
            await start_task
        assert driver.rx_running is False
    finally:
        gate.set()  # release the stuck background probe so the worker exits
        await ws.close()
        await session.close()
        await server.close()
        await await_until(
            lambda: bounded_portaudio_pool.inflight == before,
            timeout=5.0,
            description="abandoned probe worker to drain",
        )
        await drain_pool()


@pytest.mark.timeout(10)
async def test_probe_recovers_after_permission_granted() -> None:
    """A later start (e.g. the prompt answered) must open RX again."""
    gate = threading.Event()
    driver, backend = _make_driver()
    backend.block_probe = gate.wait

    with pytest.raises(AudioCaptureOpenTimeoutError):
        await driver.start_rx(lambda _frame: None)
    assert driver.rx_running is False

    gate.set()
    await drain_pool()  # let the abandoned probe settle
    backend.block_probe = None  # simulate the permission granted

    await driver.start_rx(lambda _frame: None)
    assert driver.rx_running is True
    await driver.stop_rx()


@pytest.mark.timeout(10)
async def test_stop_rx_off_loop_and_bounded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stuck stream stop must run off the loop and fail within the bound.

    ``stream.stop()`` is the same synchronous Pa_StopStream/Pa_CloseStream
    call class as the open (MOR-1438 F2 made the ABANDONED-handle close
    off-loop; this covers the ordinary stop_rx path).
    """
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    gate = threading.Event()
    driver, backend = _make_driver()
    await driver.start_rx(lambda _frame: None)
    stream = backend.rx_streams[-1]
    stream.block_stop = gate.wait

    ticker = _Ticker()
    ticker_task = ticker.start()
    try:
        with pytest.raises(AudioCaptureOpenTimeoutError):
            await driver.stop_rx()
    finally:
        await ticker.stop()
        await ticker_task

    assert ticker.progressed >= 3, (
        "event loop should keep making progress while the stop is stuck"
    )
    assert driver.rx_running is False
    assert stream.stop_thread_ident is not None
    assert stream.stop_thread_ident != threading.get_ident(), (
        "stream stop must run off the event-loop thread"
    )
    assert any("stream stop" in w.getMessage() for w in _warnings(caplog)), (
        "timeout warning must name the stuck operation"
    )

    gate.set()  # let the abandoned background stop finally complete
    await drain_pool()
    assert stream.stopped_count == 1, "background stop must still complete"


@pytest.mark.timeout(10)
async def test_enumeration_timeout_bounded(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Device enumeration (sd.query_devices + topology resolve) is also a
    PortAudio call on the web-server start path — bounded the same way."""
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    gate = threading.Event()
    driver, backend = _make_driver()
    devices = _fake_devices()

    def _blocked_list() -> list[AudioDeviceInfo]:
        gate.wait()
        return devices

    monkeypatch.setattr(backend, "list_devices", _blocked_list)

    ticker = _Ticker()
    ticker_task = ticker.start()
    try:
        with pytest.raises(AudioCaptureOpenTimeoutError):
            await driver.start_rx(lambda _frame: None)
    finally:
        await ticker.stop()
        await ticker_task
        gate.set()
        await drain_pool()

    assert ticker.progressed >= 3
    assert driver.rx_running is False
    assert any("PortAudio operation" in w.getMessage() for w in _warnings(caplog)), (
        "timeout warning must identify the bounded operation safely"
    )


@pytest.mark.timeout(10)
async def test_duplex_mode_cold_cache_never_touches_portaudio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold ``duplex_mode`` read must not enumerate PortAudio on the loop.

    ``duplex_mode`` is reachable from the web server with a COLD cache
    (``radio_poller``, ``session.audio_setup_order``) — e.g. right after
    ``set_serial_port`` cleared the selection cache on rediscovery. The
    read is a pure cache hit (MOR-2892); any backend touch fails here.
    """
    driver, backend = _make_driver(capture_open_timeout=1.0)

    def _forbidden_list() -> list[AudioDeviceInfo]:
        raise AssertionError("duplex_mode touched PortAudio on the loop")

    monkeypatch.setattr(backend, "list_devices", _forbidden_list)

    assert driver.duplex_mode == "full"

    driver.set_serial_port("/dev/cu.usbserial-9931")
    assert driver.duplex_mode == "full"


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_late_close_counted_against_pool_bound(clock: VirtualClock) -> None:
    """A wedged late-handle close must COUNT against the pool bound.

    ``_close_late_stream`` fires as a done-callback after an abandoned
    open belatedly completes (MOR-1438 F2). Its ``stream.stop()`` is the
    same blocking Pa_StopStream/Pa_CloseStream class as every other
    bounded operation — before MOR-2892 it went through a raw
    ``run_in_executor`` and a wedged close occupied a worker WITHOUT
    being counted, so eight of them could exhaust the pool while the
    saturation guard still reported it empty.
    """
    open_gate = threading.Event()
    entered = threading.Event()
    stop_gate = threading.Event()
    driver, backend = _make_driver(monotonic=clock)

    def stuck_open() -> None:
        entered.set()
        open_gate.wait()

    backend.block_rx_open = stuck_open

    # Abandon an open; it keeps running on its worker.
    attempt = asyncio.create_task(driver.start_rx(lambda _frame: None))
    await await_until(
        entered.is_set,
        timeout=5.0,
        description="abandoned open to reach the gate",
    )
    await clock.elapse(_TEST_TIMEOUT_S)
    with pytest.raises(AudioCaptureOpenTimeoutError):
        await attempt
    stream = backend.rx_streams[-1]
    # The LATE close (submitted once the open completes) hangs on this.
    stream.block_stop = stop_gate.wait

    try:
        open_gate.set()  # the abandoned open completes -> late close fires

        # Deterministic wait: FakeRxStream.stop records the worker thread
        # BEFORE blocking, so once this is set the stuck close is in
        # flight on a worker.
        await await_until(
            lambda: stream.stop_thread_ident is not None,
            timeout=5.0,
            description="late close to start on a worker",
        )
        assert stream.stop_thread_ident is not None, (
            "the late close never started — done-callback did not fire"
        )

        assert driver._inflight_opens == 1, (
            "a wedged late close must be counted like every other "
            "bounded operation; an uncounted close silently exhausts "
            "the pool behind the saturation guard's back"
        )
        assert stream.stop_thread_ident != threading.get_ident(), (
            "the late close must run off the event-loop thread"
        )
    finally:
        stop_gate.set()
        open_gate.set()

    await await_until(
        lambda: driver._inflight_opens == 0,
        timeout=5.0,
        description="released close to uncount itself",
    )
    assert driver._inflight_opens == 0, "released close must uncount itself"


@pytest.fixture
def windows_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("rigplane.audio.usb_driver.platform.system", lambda: "Windows")
    monkeypatch.setattr("rigplane.audio.usb_driver._USB_TOPOLOGY_TIMEOUT_S", 0.02)
    monkeypatch.setattr(
        "rigplane.audio._usb_raw_windows.read_raw_windows",
        lambda timeout_s: RawWindows("cfgmgr32", ()),
    )


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_optional_pnp_timeout_falls_back_while_worker_stays_tracked(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, windows_selection: None
) -> None:
    from rigplane.audio.usb_driver import bounded_portaudio_pool

    gate = threading.Event()
    entered = threading.Event()
    driver, backend = _make_driver(capture_open_timeout=0.5, monotonic=clock)
    before = bounded_portaudio_pool.inflight
    seen: list[list] = []
    select = driver._select_topology_devices

    def record_selection(devices, records, serial_port):
        seen.append(records.devnodes)
        return select(devices, records, serial_port)

    monkeypatch.setattr(driver, "_select_topology_devices", record_selection)

    def slow_pnp(timeout_s):
        entered.set()
        gate.wait()
        return RawWindows("cfgmgr32", ())

    monkeypatch.setattr("rigplane.audio._usb_raw_windows.read_raw_windows", slow_pnp)
    driver.set_serial_port("COM3")
    started = clock()
    try:
        start_task = asyncio.create_task(driver.start_rx(lambda _frame: None))
        await await_until(
            entered.is_set,
            timeout=5.0,
            description="optional topology read to reach the gate",
        )
        await clock.elapse(0.05)
        await await_until(
            lambda: driver.rx_running,
            timeout=5.0,
            description="RX to open after the topology fallback",
        )
        await start_task
        assert entered.is_set()
        assert clock() - started < 0.4
        assert driver.rx_running
        assert bounded_portaudio_pool.inflight == before + 1
        selected = driver.selected_rx_device
        driver.set_serial_port("COM7")
        gate.set()
        await await_until(
            lambda: bounded_portaudio_pool.inflight == before,
            timeout=5.0,
            description="abandoned topology worker to drain",
        )
        assert bounded_portaudio_pool.inflight == before
        assert seen == [()], "late topology must never enter mapping or publish a cache"
        assert driver.selected_rx_device is None
        assert selected is not None
    finally:
        gate.set()
        await driver.stop_rx()


@pytest.mark.timeout(10)
@virtual_clock
async def test_optional_pnp_timeout_refuses_indistinguishable_radios(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    windows_selection: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from rigplane.audio.usb_driver import (
        AudioTopologyUnavailableError,
        audio_start_failure_reason,
    )

    gate = threading.Event()
    entered = threading.Event()
    devices = _fake_devices() + [
        AudioDeviceInfo(
            id=AudioDeviceId(2),
            name="USB Audio CODEC",
            input_channels=1,
            output_channels=1,
        )
    ]
    backend = FakeAudioBackend(devices)

    def blocked_read(timeout_s: float) -> RawWindows:
        entered.set()
        gate.wait()
        return RawWindows("cfgmgr32", ())

    monkeypatch.setattr(
        "rigplane.audio._usb_raw_windows.read_raw_windows",
        blocked_read,
    )
    driver = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        monotonic=clock,
    )

    def waiting():
        flight = driver._usb_tree_read
        return flight if flight is not None and flight.waiter is not None else None

    task = asyncio.create_task(driver.start_rx(lambda _frame: None))
    try:
        await await_until(entered.is_set)
        flight = await await_until(waiting)
        with (
            caplog.at_level(logging.WARNING, logger="rigplane.audio.usb_driver"),
            pytest.raises(AudioTopologyUnavailableError, match="ambiguous") as raised,
        ):
            await clock.elapse(0.021)  # windows_selection gives topology 20 ms.
            await task
        assert audio_start_failure_reason(raised.value) == "usb_topology_unavailable"
        assert raised.value.pairing_check == "device_tree_read_budget_exceeded"
        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "did not settle" in r.getMessage()
        ]
        assert len(warnings) == 1
        overrun = raised.value.tree_overrun
        assert overrun is not None
        assert overrun.cause == "native_pending"
        assert overrun.duration_ms == 20
        assert not flight.future.done()
        assert f"cause={overrun.cause}" in warnings[0].getMessage()
        assert f"{overrun.duration_ms / 1000:.3f}s" in warnings[0].getMessage()
        assert not backend.rx_streams
        assert driver.selected_rx_device is None
    finally:
        gate.set()
        await asyncio.gather(task, return_exceptions=True)
        await await_until(lambda: bounded_portaudio_pool.inflight == 0)


@pytest.mark.timeout(10)
async def test_windows_selection_has_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
    windows_selection: None,
    virtual_clock: VirtualClock,
) -> None:
    """One shared deadline for enumeration + mapping, on virtual time.

    Enumeration burns 0.055 of the 0.08 budget on the virtual clock, then
    the mapping blocks on a worker. A fresh per-stage budget would let
    the mapping run another 0.08; the shared deadline must expire it at
    0.08 total. No real sleep: the old ``time.monotonic() - started <
    0.12`` around a real 0.055 s sleep measured 0.168 s on a busy xdist
    worker (MOR-4946).
    """
    from rigplane.audio.usb_driver import (
        audio_start_failure_reason,
        bounded_portaudio_pool,
    )

    gate = threading.Event()
    entered = threading.Event()
    backend = FakeAudioBackend(_fake_devices())
    driver = UsbAudioDriver(
        backend=backend,
        capture_open_timeout=0.08,
        monotonic=virtual_clock,
    )
    before = bounded_portaudio_pool.inflight
    driver.set_serial_port("COM3")
    devices = _fake_devices()

    def delayed_list():
        virtual_clock.advance(0.055)
        return devices

    monkeypatch.setattr(backend, "list_devices", delayed_list)
    original = driver._select_topology_devices

    def delayed_mapping(*args):
        entered.set()
        gate.wait()
        return original(*args)

    monkeypatch.setattr(driver, "_select_topology_devices", delayed_mapping)
    started = virtual_clock()
    task = asyncio.create_task(driver.start_rx(lambda _frame: None))
    try:
        await await_until(
            entered.is_set,
            timeout=5.0,
            description="topology mapping to reach its gate",
        )
        assert virtual_clock() - started == pytest.approx(0.055)
        await virtual_clock.elapse(0.026)
        with pytest.raises(AudioCaptureOpenTimeoutError) as raised:
            await task
        # One deadline: 0.055 enumeration + 0.026 into the mapping crosses
        # the single 0.08 budget, well under a fresh-budget 0.055 + 0.08.
        assert virtual_clock() - started == pytest.approx(0.081)
        assert virtual_clock() - started < 0.12
        assert audio_start_failure_reason(raised.value) == "open_timeout"
        assert not backend.rx_streams
        assert driver.selected_rx_device is None
    finally:
        gate.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await await_until(
            lambda: bounded_portaudio_pool.inflight == before,
            timeout=5.0,
            description="abandoned mapping worker to drain",
        )
    assert driver.selected_rx_device is None


@virtual_clock(inline_threads=False)
@pytest.mark.timeout(10)
async def test_windows_cancelled_or_rebound_pnp_cannot_publish_selection(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, windows_selection: None
) -> None:
    from rigplane.audio.usb_driver import AudioDriverLifecycleError

    for cancel in (False, True):
        gate = threading.Event()
        entered = threading.Event()
        driver, backend = _make_driver(capture_open_timeout=0.5, monotonic=clock)

        def slow_pnp(timeout_s):
            entered.set()
            gate.wait()
            return RawWindows("cfgmgr32", ())

        monkeypatch.setattr(
            "rigplane.audio._usb_raw_windows.read_raw_windows", slow_pnp
        )
        before = bounded_portaudio_pool.inflight
        driver.set_serial_port("COM3")
        task = asyncio.create_task(driver.start_rx(lambda _frame: None))
        try:
            await await_until(
                entered.is_set,
                timeout=5.0,
                description="optional topology read to reach the gate",
            )
            assert entered.is_set()
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                driver.set_serial_port("COM7")
                await clock.elapse(0.05)
                with pytest.raises(AudioDriverLifecycleError):
                    await task
            assert not backend.rx_streams
        finally:
            gate.set()
            await await_until(
                lambda: bounded_portaudio_pool.inflight == before,
                timeout=5.0,
                description="abandoned topology worker to drain",
            )
            await drain_pool()
        assert driver.selected_rx_device is None


@pytest.mark.timeout(10)
@pytest.mark.parametrize("unavailable", ["empty", "reader_error"])
async def test_windows_override_bypasses_pnp_and_aliases_or_halves_are_one_pair(
    monkeypatch: pytest.MonkeyPatch, windows_selection: None, unavailable
) -> None:
    def forbidden(timeout_s):
        raise AssertionError("explicit override queried topology")

    monkeypatch.setattr("rigplane.audio._usb_raw_windows.read_raw_windows", forbidden)
    backend = FakeAudioBackend(_fake_devices())
    driver = UsbAudioDriver(backend=backend, serial_port="COM3", rx_device="1")
    await driver.start_rx(lambda _frame: None)
    await driver.stop_rx()

    def unreadable(timeout_s):
        if unavailable == "reader_error":
            raise OSError("topology unavailable")
        return RawWindows("cfgmgr32", ())

    monkeypatch.setattr("rigplane.audio._usb_raw_windows.read_raw_windows", unreadable)
    for devices in (
        [
            AudioDeviceInfo(
                id=AudioDeviceId(i),
                name="USB Audio CODEC",
                input_channels=1,
                output_channels=1,
                platform_uid="same-physical-device",
            )
            for i in (1, 2)
        ],
        [
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="USB Audio CODEC",
                input_channels=1,
            ),
            AudioDeviceInfo(
                id=AudioDeviceId(2),
                name="USB Audio CODEC",
                output_channels=1,
            ),
        ],
    ):
        backend = FakeAudioBackend(devices)
        driver = UsbAudioDriver(backend=backend, serial_port="COM3")
        await driver.start_rx(lambda _frame: None)
        assert driver.rx_running
        await driver.stop_rx()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "change,reason,category",
    [
        (None, None, None),
        ("parent", "topology_incomplete", "usb_topology_unavailable"),
        ("no_codec", "no_codec", "usb_topology_unavailable"),
        ("names", "endpoint_names", "usb_topology_names"),
    ],
)
async def test_windows_valid_topology_and_wrong_parent_never_share_fallback(
    monkeypatch: pytest.MonkeyPatch, windows_selection: None, change, reason, category
) -> None:
    from rigplane.audio.usb_driver import audio_start_failure_reason
    from test_usb_pairing_windows import _inject_windows, _synthetic_session

    session = _synthetic_session()
    rows = session["raw"]["windows"]["devnodes"]
    if change == "parent":
        next(row for row in rows if row["class_name"] == "MEDIA")["parent_id"] = (
            "WRONG-RADIO"
        )
    elif change == "no_codec":
        session["raw"]["windows"]["devnodes"] = [
            row for row in rows if row["class_name"] != "AudioEndpoint"
        ]
    elif change == "names":
        for device in session["raw"]["portaudio"]["devices"]:
            device["name"] = "Unlisted"
    backend, sd = _inject_windows(monkeypatch, session)
    thread_ids: list[int] = []
    query = sd.query_devices

    def query_devices():
        thread_ids.append(threading.get_ident())
        return query()

    sd.query_devices = query_devices
    driver = UsbAudioDriver(
        backend=backend, serial_port="COM3", capture_open_timeout=0.5
    )
    if change is None:
        await driver.start_rx(lambda _frame: None)
        assert driver.selected_rx_device.index == 1
        await driver.stop_rx()
    else:
        with pytest.raises(RuntimeError) as raised:
            await driver.start_rx(lambda _frame: None)
        if isinstance(raised.value, AudioCaptureOpenTimeoutError):
            # Loaded CI host: the mapping never ran before the shared
            # selection deadline expired (MOR-4214). The timeout carries
            # the same typed reason shape as the refusal.
            assert raised.value.reason == "open_timeout"
            assert audio_start_failure_reason(raised.value) == "open_timeout"
        else:
            assert raised.value.reason == reason
            assert audio_start_failure_reason(raised.value) == category
        assert not backend.rx_streams
        assert driver.selected_rx_device is None
    assert thread_ids and all(t != threading.get_ident() for t in thread_ids)


@virtual_clock
@pytest.mark.timeout(30)
async def test_capture_open_timeout_carries_typed_reason(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, windows_selection: None
) -> None:
    """The selection-deadline timeout must carry the typed reason (MOR-4214).

    Regression: the timeout error had no ``.reason``, so when a slow host
    expired the shared selection deadline before the mapping ran, the
    failure crashed with ``AttributeError`` instead of a classifiable
    ``open_timeout``. The virtual clock burns the whole budget inside
    enumeration, so the timeout path is reached with no real-time race.
    """
    from rigplane.audio.usb_driver import audio_start_failure_reason
    from test_usb_pairing_windows import _inject_windows, _synthetic_session

    total_budget = 0.5
    backend, _sd = _inject_windows(monkeypatch, _synthetic_session())
    devices = backend.list_devices()
    driver = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        capture_open_timeout=total_budget,
        monotonic=clock,
    )

    def delayed_list():
        clock.advance(total_budget + 1.0)
        return devices

    monkeypatch.setattr(backend, "list_devices", delayed_list)
    with pytest.raises(AudioCaptureOpenTimeoutError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert raised.value.reason == "open_timeout"
    assert audio_start_failure_reason(raised.value) == "open_timeout"
    assert not backend.rx_streams
    assert driver.selected_rx_device is None


@pytest.mark.timeout(30)
async def test_actual_windows_resolver_mapping_shares_selection_deadline(
    monkeypatch: pytest.MonkeyPatch,
    windows_selection: None,
    virtual_clock: VirtualClock,
) -> None:
    await _assert_windows_resolver_mapping_shares_selection_deadline(
        monkeypatch, virtual_clock, mapping_submission_delay_s=0.0
    )


@pytest.mark.timeout(60)
async def test_actual_windows_resolver_mapping_shares_selection_deadline_under_load(
    monkeypatch: pytest.MonkeyPatch,
    windows_selection: None,
    virtual_clock: VirtualClock,
) -> None:
    for _ in range(50):
        with monkeypatch.context() as iteration:
            await _assert_windows_resolver_mapping_shares_selection_deadline(
                iteration, virtual_clock, mapping_submission_delay_s=0.02
            )


async def _assert_windows_resolver_mapping_shares_selection_deadline(
    monkeypatch: pytest.MonkeyPatch,
    clock: VirtualClock,
    *,
    mapping_submission_delay_s: float,
) -> None:
    """The driver's selection deadline and the pool's own bound share one clock.

    ``clock`` is the test loop's time (the ``virtual_clock`` fixture) and
    the driver's ``monotonic``: the bound ``run_bounded`` puts on the
    resolver is ``asyncio.wait`` on this loop, so it expires when the clock
    says the selection deadline is gone, whatever the runner is doing
    (MOR-5212: with real time the bound expired before a loaded worker had
    even reached the gated SDK call). The worker threads stay real: the
    test waits for the resolver to reach the gate, then advances the clock
    past the bound.
    """
    from rigplane.audio.usb_driver import _UsbTreeRead, bounded_portaudio_pool
    from test_usb_pairing_windows import _inject_windows, _synthetic_session

    total_budget = 0.25
    enum_budget_consumed = 0.07
    backend, sd = _inject_windows(monkeypatch, _synthetic_session())
    driver = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        capture_open_timeout=total_budget,
        monotonic=clock,
    )
    devices = backend.list_devices()
    gate = threading.Event()
    entered = threading.Event()
    sdk_threads: list[int] = []
    submissions: list[tuple[str, float]] = []
    topology_reads: list[Future] = []
    run_bounded = bounded_portaudio_pool.run_bounded
    submit_tracked_sync = bounded_portaudio_pool.submit_tracked_sync

    def record_topology_submission(fn, *, reserve_workers):
        future = submit_tracked_sync(fn, reserve_workers=reserve_workers)
        topology_reads.append(future)
        return future

    monkeypatch.setattr(
        bounded_portaudio_pool, "submit_tracked_sync", record_topology_submission
    )

    async def record_submission(fn, *, what, direction, timeout, warn_on_timeout=True):
        if len(submissions) == 2 and mapping_submission_delay_s:
            # A loaded loop thread: the bound above was computed, the
            # submission lands this much later.
            await clock.sleep(mapping_submission_delay_s)
        submissions.append((what, timeout))
        return await run_bounded(
            fn,
            what=what,
            direction=direction,
            timeout=timeout,
            warn_on_timeout=warn_on_timeout,
        )

    wait = _UsbTreeRead.wait

    async def record_topology_wait(read, timeout):
        submissions.append(("optional USB topology", timeout))
        return await wait(read, timeout)

    monkeypatch.setattr(_UsbTreeRead, "wait", record_topology_wait)

    def delayed_list():
        clock.advance(enum_budget_consumed)
        return devices

    query = sd.query_devices

    def query_devices():
        sdk_threads.append(threading.get_ident())
        entered.set()
        gate.wait()
        return query()

    monkeypatch.setattr(bounded_portaudio_pool, "run_bounded", record_submission)
    monkeypatch.setattr(backend, "list_devices", delayed_list)
    sd.query_devices = query_devices
    attempt = asyncio.create_task(driver.start_rx(lambda _frame: None))
    try:
        # Real event: the resolver worker (a real thread) reached the gated
        # SDK call, so the mapping's bound is the one timer left on the loop.
        await await_until(
            lambda: entered.is_set() or attempt.done(),
            timeout=10.0,
            description="the resolver worker to reach the gated SDK call",
        )
        assert not attempt.done(), "start_rx ended before the mapping was bounded"
        assert entered.is_set(), "actual resolver must reach the gated SDK call"
        assert sdk_threads and all(t != threading.get_ident() for t in sdk_threads)
        await clock.elapse(submissions[2][1] + 1e-6)
        with pytest.raises(AudioCaptureOpenTimeoutError):
            await attempt
        assert [what for what, _ in submissions] == [
            "device enumeration",
            "optional USB topology",
            "device enumeration",
        ]
        enum_timeout = submissions[0][1]
        pnp_timeout = submissions[1][1]
        mapping_timeout = submissions[2][1]
        selection_deadline = total_budget
        assert enum_timeout == pytest.approx(selection_deadline, abs=1e-6)
        assert mapping_timeout == pytest.approx(
            selection_deadline - enum_budget_consumed, abs=1e-6
        ), "mapping must reuse the original selection deadline, not a fresh budget"
        assert mapping_timeout < enum_timeout - 0.05
        reserve = min(0.25, total_budget / 4)
        assert 0 < pnp_timeout <= 0.02
        assert enum_budget_consumed + pnp_timeout <= selection_deadline - reserve + 1e-6
        assert len(topology_reads) == 1
        assert topology_reads[0].done()
        # The SDK gate holds the mapping worker. The topology future can
        # already be done while the pool's decrement callback is still pending.
        await await_until(
            lambda: bounded_portaudio_pool.inflight == 1,
            timeout=10.0,
            description="topology worker to release its pool slot",
        )
        assert bounded_portaudio_pool.inflight == 1
        assert not backend.rx_streams
        assert driver.selected_rx_device is None
        assert driver.selected_tx_device is None
    finally:
        gate.set()
        if not attempt.done():
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
        # ``drain_pool`` parks on ``asyncio.sleep``, which a virtual loop
        # only leaves on ``elapse``: the same real-event wait bounds it here.
        await await_until(
            lambda: bounded_portaudio_pool.inflight == 0,
            timeout=10.0,
            description="topology and mapping workers to drain",
        )
    assert driver.selected_rx_device is None
    assert driver.selected_tx_device is None
    assert not backend.rx_streams
