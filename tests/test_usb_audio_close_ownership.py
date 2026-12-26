"""Driver-level native close failures retain the handle and its COM lease."""

from __future__ import annotations

import asyncio
import ctypes
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rigplane.audio import backend, usb_driver
from rigplane.testing.timing import VirtualClock, await_until

from _mor3777_pool_observer import PoolPhaseObserver, current_for, set_current


@pytest.fixture
def fake_ownership_driver(monkeypatch: pytest.MonkeyPatch):
    pool = usb_driver._BoundedPortAudioPool()
    # MOR-3777 diagnostics: fixture-scoped phase ring plus production
    # INFO caller/native states captured at emission; bounded block is
    # printed after executor shutdown below (pytest keeps it silent on
    # passing runs).
    observer = PoolPhaseObserver(pool)
    observer.attach(monkeypatch, usb_driver.logger)
    set_current(observer)
    monkeypatch.setattr(usb_driver, "bounded_portaudio_pool", pool)
    monkeypatch.setattr(usb_driver, "_get_uid_map", lambda: {})
    monkeypatch.setattr(usb_driver, "resolve_usb_duplex_mode", lambda *_args: "full")
    devices = [
        backend.AudioDeviceInfo(
            id=backend.AudioDeviceId(index),
            name=f"USB Audio CODEC {index}",
            input_channels=2,
            output_channels=2,
            default_samplerate=48_000,
        )
        for index in (1, 2)
    ]
    fake = backend.FakeAudioBackend(devices)

    def make(device: int = 1):
        return usb_driver.UsbAudioDriver(
            backend=fake,
            rx_device=f"USB Audio CODEC {device}",
            tx_device=f"USB Audio CODEC {device}",
            capture_open_timeout=0.1,
        )

    yield pool, fake, make
    pool._executor.shutdown(wait=True)
    set_current(None)
    observer.flush()
    observer.close()


async def _drain(pool: usb_driver._BoundedPortAudioPool) -> None:
    await await_until(
        lambda: not pool.inflight,
        timeout=5.0,
        description="bounded pool to settle",
    )
    observer = current_for(pool)
    if observer is not None:
        observer.mark_pool_state("after_drain")


@pytest.mark.parametrize("kind", ["rx", "tx", "duplex"])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("late_failure", [False, True])
@pytest.mark.timeout(10)
async def test_pending_open_blocks_same_endpoint_until_settled_and_closed(
    fake_ownership_driver,
    virtual_clock: VirtualClock,
    kind: str,
    cancel: bool,
    late_failure: bool,
) -> None:
    pool, fake, make = fake_ownership_driver
    owner, replacement, unrelated = make(), make(), make(2)
    entered, release = threading.Event(), threading.Event()

    def blocked_open() -> None:
        entered.set()
        assert release.wait(5)
        if late_failure:
            raise RuntimeError("late start refused")

    hook = f"block_{kind}_open"
    setattr(fake, hook, blocked_open)
    attempt = asyncio.create_task(_start(owner, kind))
    try:
        await await_until(
            entered.is_set,
            timeout=2.0,
            description="worker to block in open",
        )
        if cancel:
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        else:
            await virtual_clock.elapse(0.2)
            with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
                await attempt
        streams = getattr(fake, f"{kind}_streams")
        old = streams[0]
        setattr(fake, hook, None)
        replacement_open = asyncio.create_task(_start(replacement, kind))
        # The replacement must get past enumeration and the format probe
        # (its stream object exists) before the timer fires: otherwise the
        # elapse could time out enumeration instead of the ownership wait,
        # and the same exception type would make the verdict vacuous.
        await await_until(
            lambda: len(getattr(fake, f"{kind}_streams")) == 2,
            timeout=2.0,
            description="replacement to reach the conflicting open",
        )
        await virtual_clock.elapse(0.2)
        with pytest.raises(
            usb_driver.AudioCaptureOpenTimeoutError,
            match="stream start has not settled",
        ):
            await replacement_open
        assert all(stream.started_count == 0 for stream in streams)
        assert old.stopped_count == 0
        await _start(unrelated, kind)
        assert getattr(unrelated, f"{kind}_running", unrelated.tx_running)
        await getattr(unrelated, f"stop_{kind}")()
        release.set()
        await _drain(pool)
        assert old.stopped_count == 1
        await _start(replacement, kind)
        await getattr(replacement, f"stop_{kind}")()
    finally:
        release.set()
        if not attempt.done():
            attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await _drain(pool)


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.timeout(10)
async def test_retired_rx_callback_cannot_update_health_or_replacement(
    fake_ownership_driver, virtual_clock: VirtualClock, cancel: bool
) -> None:
    pool, fake, make = fake_ownership_driver
    driver = make()
    driver._capture_open_timeout = 0.1
    entered, release, closing, closed = (threading.Event() for _ in range(4))

    def blocked_open() -> None:
        entered.set()
        assert release.wait(5)

    def blocked_close() -> None:
        closing.set()
        assert closed.wait(5)

    fake.block_rx_open = blocked_open
    first: list[bytes] = []
    second: list[bytes] = []
    attempt = asyncio.create_task(driver.start_rx(first.append))
    try:
        await await_until(
            entered.is_set,
            timeout=2.0,
            description="worker to block in open",
        )
        old = fake.rx_streams[0]
        old.block_stop = blocked_close
        if cancel:
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await attempt
        else:
            await virtual_clock.elapse(0.2)
            with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
                await attempt
        fake.block_rx_open = None
        retry = asyncio.create_task(driver.start_rx(second.append))
        await virtual_clock.elapse(0)
        release.set()
        await await_until(
            closing.is_set,
            timeout=2.0,
            description="late close to block",
        )
        # The retry itself must have reached its conflicting cleanup stop
        # (past enumeration, probe and open) before the timer fires: the
        # blocked close above can also come from the abandoned owner's late
        # cleanup, which would leave the retry still in enumeration and let
        # the elapse time that out instead — same exception, wrong phase.
        await await_until(
            lambda: len(fake.rx_streams) == 2,
            timeout=2.0,
            description="replacement to reach the conflicting open",
        )
        await await_until(
            lambda: not pool._opens,
            timeout=2.0,
            description="abandoned open to settle",
        )
        await virtual_clock.elapse(0)
        assert old._callback is not None
        stale = old._callback
        for _ in range(500):
            stale(bytes(1920))
        assert first == second == []
        assert not driver.rx_silent
        await virtual_clock.elapse(0.2)
        with pytest.raises(
            usb_driver.AudioCaptureOpenTimeoutError,
            match="stream stop timed out",
        ):
            await retry
        closed.set()
        await _drain(pool)
        await driver.start_rx(second.append)
        stale(bytes(1920))
        assert second == []
        fake.rx_streams[-1].inject_frame(b"\x01\x00" * 960)
        assert len(second) == 1
        await driver.stop_rx()
        stale(bytes(1920))
        assert len(second) == 1
    finally:
        release.set()
        closed.set()
        if not attempt.done():
            attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await _drain(pool)


@pytest.mark.parametrize(
    ("kind", "replacement_kind", "conflicts"),
    [
        ("rx", "duplex", True),
        ("tx", "duplex", True),
        ("duplex", "rx", True),
        ("duplex", "tx", True),
        ("rx", "tx", False),
        ("tx", "rx", False),
    ],
)
@pytest.mark.timeout(10)
async def test_pending_endpoint_overlap_preserves_full_duplex_directions(
    fake_ownership_driver,
    virtual_clock: VirtualClock,
    kind: str,
    replacement_kind: str,
    conflicts: bool,
) -> None:
    pool, fake, make = fake_ownership_driver
    owner, replacement = make(), make()
    entered, release = threading.Event(), threading.Event()

    def blocked_open() -> None:
        entered.set()
        assert release.wait(5)

    setattr(fake, f"block_{kind}_open", blocked_open)
    try:
        owner_open = asyncio.create_task(_start(owner, kind))
        await await_until(
            entered.is_set,
            timeout=2.0,
            description="worker to block in open",
        )
        await virtual_clock.elapse(0.2)
        with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
            await owner_open
        old = getattr(fake, f"{kind}_streams")[0]
        setattr(fake, f"block_{kind}_open", None)
        if conflicts:
            conflict_open = asyncio.create_task(_start(replacement, replacement_kind))
            # The conflicting open must get past enumeration and the format
            # probe (its stream object exists) before the timer fires, or
            # the elapse could time out enumeration instead of the
            # ownership wait with the same exception type.
            await await_until(
                lambda: getattr(fake, f"{replacement_kind}_streams"),
                timeout=2.0,
                description="replacement to reach the conflicting open",
            )
            await virtual_clock.elapse(0.2)
            with pytest.raises(
                usb_driver.AudioCaptureOpenTimeoutError,
                match="stream start has not settled",
            ):
                await conflict_open
        else:
            await _start(replacement, replacement_kind)
            await getattr(replacement, f"stop_{replacement_kind}")()
        assert old.started_count == old.stopped_count == 0
        release.set()
        await _drain(pool)
        assert old.stopped_count == 1
        await _start(replacement, replacement_kind)
        await getattr(replacement, f"stop_{replacement_kind}")()
    finally:
        release.set()
        await _drain(pool)


@pytest.mark.timeout(10)
async def test_inflight_retired_rx_callback_cannot_reach_new_subscriber_or_health(
    fake_ownership_driver,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, fake, make = fake_ownership_driver
    driver = make()
    owner_thread = threading.get_ident()
    submitted, release = threading.Event(), threading.Event()
    watchdog_factory = driver._silence_watchdog
    monkeypatch.setattr(usb_driver, "_SILENCE_WARN_SECONDS", 0)

    def paused_watchdog(callback, frame_ms):
        watchdog = watchdog_factory(callback, frame_ms)

        def watch(frame):
            if threading.get_ident() != owner_thread:
                submitted.set()
                assert release.wait(5)
            watchdog(frame)

        return watch

    monkeypatch.setattr(driver, "_silence_watchdog", paused_watchdog)
    first: list[bytes] = []
    second: list[bytes] = []
    await driver.start_rx(first.append)
    stale = fake.rx_streams[-1]._callback
    assert stale is not None

    def native_frame() -> None:
        stale(bytes(1920))
        submitted.set()

    worker = threading.Thread(target=native_frame)
    worker.start()
    try:
        # Blocks the loop on purpose, exactly as the real-clock original did.
        # The native thread only hands the frame to the old stream's loop
        # handoff; the loop drains it on its next turn, and ``stop_rx`` below
        # retires the old generation before its first await, so the drained
        # frame finds it retired. A wait that yielded to the loop
        # (``await_until``) let the loop drain the frame to ``first`` — the
        # live subscriber at that moment — before the stop: a different
        # scenario, and ``first == []`` failed about every other run.
        assert submitted.wait(2)
        await driver.stop_rx()
        await driver.start_rx(second.append)
        release.set()
        await await_until(
            lambda: not worker.is_alive(),
            timeout=2.0,
            description="native frame worker to exit",
        )
        assert first == []
        assert (second, driver.rx_silent) == ([], False)
        fake.rx_streams[-1].inject_frame(b"\x01\x00" * 960)
        assert len(second) == 1
    finally:
        release.set()
        await asyncio.to_thread(worker.join)
        await driver.stop_rx()
        await _drain(pool)


@pytest.mark.timeout(10)
async def test_pending_start_is_not_stopped_concurrently_and_refused_close_is_owned(
    fake_ownership_driver,
    virtual_clock: VirtualClock,
) -> None:
    pool, fake, make = fake_ownership_driver
    driver, replacement = make(), make()
    entered, release = threading.Event(), threading.Event()
    closes = 0

    def blocked_open() -> None:
        entered.set()
        assert release.wait(5)

    def refuse_close() -> None:
        nonlocal closes
        closes += 1
        if closes < 3:
            raise RuntimeError("close refused")

    fake.block_rx_open = blocked_open
    try:
        pending_open = asyncio.create_task(driver.start_rx(lambda _frame: None))
        await await_until(
            entered.is_set,
            timeout=2.0,
            description="worker to block in open",
        )
        await virtual_clock.elapse(0.2)
        with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
            await pending_open
        old = fake.rx_streams[0]
        assert entered.is_set()
        old.block_stop = refuse_close
        pending_stop = asyncio.create_task(
            pool.stop_stream_bounded(old, direction="rx", timeout=0.1)
        )
        await virtual_clock.elapse(0.2)
        with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
            await pending_stop
        assert closes == 0
        release.set()
        await _drain(pool)
        assert closes == 1
        fake.block_rx_open = None
        with pytest.raises(RuntimeError, match="close refused"):
            await replacement.start_rx(lambda _frame: None)
        assert all(stream.started_count == 0 for stream in fake.rx_streams[1:])
        await replacement.start_rx(lambda _frame: None)
        assert closes == 3
        await replacement.stop_rx()
    finally:
        release.set()
        await _drain(pool)


@pytest.fixture
def native_driver(monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock):
    # ``virtual_clock``: the driver's stop bound must not run on the runner's
    # clock. The native calls here are fakes on a real worker thread, so a
    # loaded runner could miss the bound and raise the timeout instead of the
    # fake's own error (MOR-3326). Tests that use this fixture set a real-time
    # watchdog, because a bound nobody elapses never fires.
    events: list[str] = []
    handles: list[object] = []
    state = SimpleNamespace(fail_start=False, fail_close=False)

    def retain(pointer: object) -> int:
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] = 123
        events.append("retain")
        return 0

    def release(cookie: ctypes.c_void_p) -> int:
        assert cookie.value == 123
        events.append("release")
        return 0

    ole32 = SimpleNamespace(
        CoIncrementMTAUsage=Mock(side_effect=retain),
        CoDecrementMTAUsage=Mock(side_effect=release),
        CoInitializeEx=Mock(return_value=0),
        CoUninitialize=Mock(),
    )
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=ole32), raising=False)
    monkeypatch.setattr(backend, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(usb_driver, "sys", SimpleNamespace(platform="win32"))
    # The duplex policy reads platform.system(), not sys.platform: simulate
    # the same Windows host so the same-index CODEC pair stays "full".
    monkeypatch.setattr(usb_driver.platform, "system", lambda: "Windows")

    class NativeStream:
        def __init__(self, **_kwargs: object) -> None:
            handles.append(self)
            events.append("open")

        def start(self) -> None:
            events.append("start")
            if state.fail_start:
                state.fail_start = False
                raise RuntimeError("start refused")

        def stop(self) -> None:
            events.append("stop")

        def close(self) -> None:
            events.append("close")
            if state.fail_close:
                state.fail_close = False
                raise RuntimeError("close refused")
            events.append("closed")

    sd = SimpleNamespace(
        InputStream=NativeStream,
        OutputStream=NativeStream,
        Stream=NativeStream,
        check_input_settings=lambda **_kwargs: None,
        check_output_settings=lambda **_kwargs: None,
    )
    driver = usb_driver.UsbAudioDriver(
        backend=backend.PortAudioBackend(dependency_loader=lambda: (sd, object())),
        channels=2,
        capture_open_timeout=1.0,
    )
    device = usb_driver.UsbAudioDevice(19, "USB Audio CODEC", 2, 2)

    async def select(**_kwargs: object):
        return usb_driver.UsbAudioSelection(device, device)

    monkeypatch.setattr(driver, "_select_devices_bounded", select)
    return driver, state, events, handles


async def _start(driver: usb_driver.UsbAudioDriver, kind: str) -> None:
    if kind == "tx":
        await driver.start_tx()
    else:
        await getattr(driver, f"start_{kind}")(lambda _frame: None)


@pytest.mark.timeout(10)
@pytest.mark.parametrize("kind", ["rx", "tx", "duplex"])
@pytest.mark.parametrize("retry", ["stop", "start"])
async def test_driver_retains_failed_close_until_explicit_cleanup(
    native_driver, kind: str, retry: str
) -> None:
    driver, state, events, handles = native_driver
    await _start(driver, kind)
    slot = f"_{kind}_stream"
    original = getattr(driver, slot)
    state.fail_close = True
    with pytest.raises(RuntimeError, match="close refused"):
        await getattr(driver, f"stop_{kind}")()
    assert getattr(driver, slot) is original
    assert not original.running
    assert events.count("retain") == 1
    assert "release" not in events

    if retry == "stop":
        await getattr(driver, f"stop_{kind}")()
        assert getattr(driver, slot) is None
        assert len(handles) == 1
    else:
        await _start(driver, kind)
        assert len(handles) == 2
        # The old handle must close before the replacement is constructed.
        assert events.index("closed") < events.index("open", events.index("open") + 1)
        await getattr(driver, f"stop_{kind}")()
    assert events.count("closed") == events.count("release") == len(handles)
    assert events.count("retain") == events.count("release")


@pytest.mark.timeout(10)
@pytest.mark.parametrize("kind", ["rx", "tx", "duplex"])
async def test_failed_start_and_failed_cleanup_remain_owned_by_driver(
    native_driver, kind: str
) -> None:
    driver, state, events, handles = native_driver
    state.fail_start = state.fail_close = True
    with pytest.raises(RuntimeError, match="start refused"):
        await _start(driver, kind)
    original = getattr(driver, f"_{kind}_stream")
    assert original is not None
    assert not original.running
    assert "release" not in events
    await getattr(driver, f"stop_{kind}")()
    assert getattr(driver, f"_{kind}_stream") is None
    assert len(handles) == events.count("closed") == events.count("release") == 1


@pytest.mark.timeout(10)
async def test_exclusive_handoff_refuses_replacement_after_failed_rx_close(
    native_driver, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, state, events, handles = native_driver
    monkeypatch.setattr(
        usb_driver, "resolve_usb_duplex_mode", lambda *_args: "exclusive"
    )
    await driver.start_rx(lambda _frame: None)
    original = driver._rx_stream
    state.fail_close = True
    with pytest.raises(RuntimeError, match="close refused"):
        await driver.start_tx()
    assert driver._rx_stream is original
    assert len(handles) == 1
    assert "release" not in events
    await driver.start_tx()
    assert events.count("closed") == events.count("release") == 1
    await driver.stop_rx()
    await driver.stop_tx()
    assert len(handles) == events.count("closed") == events.count("release") == 2


@pytest.mark.timeout(10)
async def test_dead_duplex_cleanup_precedes_plain_rx_replacement(native_driver) -> None:
    driver, state, events, handles = native_driver
    await driver.start_duplex(lambda _frame: None)
    original = driver._duplex_stream
    state.fail_close = True
    with pytest.raises(RuntimeError, match="close refused"):
        await driver.stop_duplex()
    state.fail_close = True
    with pytest.raises(RuntimeError, match="close refused"):
        await driver.start_rx(lambda _frame: None)
    assert driver._duplex_stream is original
    assert len(handles) == 1
    await driver.start_rx(lambda _frame: None)
    await driver.stop_rx()
    assert events.count("closed") == events.count("release") == 2


@pytest.mark.timeout(10)
async def test_timed_out_close_is_joined_without_concurrent_second_stop(
    virtual_clock: VirtualClock,
) -> None:
    pool = usb_driver._BoundedPortAudioPool()
    entered = threading.Event()
    gate = threading.Event()
    calls = 0

    class Stream:
        async def stop(self) -> None:
            nonlocal calls
            calls += 1
            entered.set()
            gate.wait(5)

    stream = Stream()
    try:
        pending_stop = asyncio.create_task(
            pool.stop_stream_bounded(stream, direction="rx", timeout=0.05)
        )
        await await_until(
            entered.is_set,
            timeout=2.0,
            description="worker to block in stop",
        )
        await virtual_clock.elapse(0.1)
        with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
            await pending_stop
        assert entered.is_set()
        first_pending = pool._stops.get(id(stream))
        assert first_pending is not None
        retry = asyncio.create_task(
            pool.stop_stream_bounded(stream, direction="rx", timeout=1.0)
        )
        await virtual_clock.elapse(0)
        # While the gate stays closed the retry must reuse the pending stop
        # submission, not queue a second worker: a regressed dedup would
        # submit a new future here, and its worker might not have run yet,
        # so the call count alone could not catch it.
        assert pool._stops.get(id(stream)) is first_pending
        assert not retry.done()
        assert calls == 1
        gate.set()
        await retry
        assert calls == 1
    finally:
        gate.set()
        pool._executor.shutdown(wait=True)


@pytest.mark.parametrize("late_open_fails", [False, True])
@pytest.mark.timeout(10)
async def test_failed_late_cleanup_retained_until_next_explicit_open(
    virtual_clock: VirtualClock,
    late_open_fails: bool,
) -> None:
    pool = usb_driver._BoundedPortAudioPool()
    gate = threading.Event()
    cleanup_attempted = threading.Event()
    events: list[str] = []

    class Abandoned:
        async def start(self) -> None:
            gate.wait(5)
            if late_open_fails:
                raise RuntimeError("late start refused")

        async def stop(self) -> None:
            events.append("close")
            cleanup_attempted.set()
            if events.count("close") == 1:
                raise RuntimeError("late close refused")
            events.append("closed")

    class Replacement:
        async def start(self) -> None:
            events.append("new open")

    abandoned, replacement = Abandoned(), Replacement()
    try:
        pending_open = asyncio.create_task(
            pool.open_stream_bounded(
                abandoned, abandoned.start(), direction="rx", timeout=0.05
            )
        )
        await await_until(
            lambda: pool.inflight == 1,
            timeout=2.0,
            description="worker to block in open",
        )
        await virtual_clock.elapse(0.1)
        with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
            await pending_open
        gate.set()
        await await_until(
            lambda: cleanup_attempted.is_set() and pool.inflight == 0,
            timeout=5.0,
            description="late cleanup to run",
        )
        assert events == ["close"]
        await pool.open_stream_bounded(
            replacement, replacement.start(), direction="rx", timeout=1.0
        )
        assert events == ["close", "close", "closed", "new open"]
    finally:
        gate.set()
        pool._executor.shutdown(wait=True)


async def test_pool_retains_failed_close_when_caller_drops_its_stream() -> None:
    """AudioBridge discards its slot after logging a close error."""
    pool = usb_driver._BoundedPortAudioPool()
    events: list[str] = []

    class Stream:
        async def stop(self) -> None:
            events.append("close")
            if events.count("close") < 3:
                raise RuntimeError("close refused")
            events.append("closed")

    class Replacement:
        async def start(self) -> None:
            events.append("new open")

    stream = Stream()
    replacement = Replacement()
    try:
        with pytest.raises(RuntimeError, match="close refused"):
            await pool.stop_stream_bounded(stream, direction="bridge", timeout=1.0)
        del stream  # The production caller no longer owns this handle.
        with pytest.raises(RuntimeError, match="close refused"):
            await pool.open_stream_bounded(
                replacement, replacement.start(), direction="bridge", timeout=1.0
            )
        assert events == ["close", "close"]
        await pool.open_stream_bounded(
            replacement, replacement.start(), direction="bridge", timeout=1.0
        )
        assert events == ["close", "close", "close", "closed", "new open"]
    finally:
        pool._executor.shutdown(wait=True)
