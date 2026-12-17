"""MOR-4030 case C: another program holds the radio's codec exclusively.

Windows refuses a shared open while an exclusive holder exists, so with
``exclusive-preferred`` the exclusive open is refused AND the shared fallback
fails too, both with the real run's ``Invalid device [PaErrorCode -9996]``: RX
never starts. That case alone (the shared failure is "device unavailable" or
"invalid device" or carries AUDCLNT_E_DEVICE_IN_USE, and the device still
enumerates with channels) is raised as ``AudioDeviceBusyError`` (start-failure
category ``device_in_use``), which the RX-start refusal frame and the
``audioReceive`` status already carry to the UI. Any other open failure keeps
its current category and message.

A fake ``sounddevice`` stands in for PortAudio: no audio device, no Windows.

P22 moved the access-denied refusal out of ``other`` into its own
``device_access_denied`` category (see tests/test_audio_access_denied_p22.py);
this file keeps the open-layer pins and every non-denied category.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
from contextlib import nullcontext

import pytest
from test_audio_backend_capture_mode_mor4030 import (
    EXCLUSIVE,
    MME_DEVICE,
    WASAPI_DEVICE,
    FakeSd,
    _backend,
)

from rigplane.audio import _windows_audio_sessions
from rigplane.audio._usb_holder import UNKNOWN_HOLDER, HolderInfo
from rigplane.audio.backend import (
    AudioBusyFacts,
    AudioDeviceBusyError,
    AudioDeviceId,
    AudioDeviceInfo,
    AudioOsError,
    FakeAudioBackend,
    _in_use_os_error,
)
from rigplane.audio.usb_driver import (
    UsbAudioDriver,
    audio_start_failure_reason,
    classify_audio_start_failure,
)
from rigplane.profiles import get_radio_profile

_BACKEND_LOGGER = "rigplane.audio.backend"


class FakePortAudioError(Exception):
    """The shape sounddevice's PortAudioError has: (message, code[, host error])."""


# The real strings from the real-Windows run (IC-7300 codec held exclusively by
# another process): BOTH the exclusive open and the shared fallback raised this.
REAL_INVALID_DEVICE = "Error opening InputStream: Invalid device [PaErrorCode -9996]"


def _real_refusal():
    return FakePortAudioError(REAL_INVALID_DEVICE, -9996)


def _in_use_shared_errors():
    return {
        "real-invalid-device": _real_refusal(),
        "device-unavailable-code": FakePortAudioError(
            "Error opening InputStream", -9985
        ),
        "device-unavailable-text": FakePortAudioError(
            "Error opening InputStream: Device unavailable [PaErrorCode -9985]"
        ),
        "host-error-in-use": FakePortAudioError(
            "Error opening InputStream: Unanticipated host error",
            -9999,
            ("Windows WASAPI", -2004287478, "AUDCLNT_E_DEVICE_IN_USE (0x8889000A)"),
        ),
    }


async def _start(backend, direction, device=WASAPI_DEVICE):
    if direction == "rx":
        stream = backend.open_rx(AudioDeviceId(device))
        await stream.start(lambda _pcm: None)
    else:
        stream = backend.open_tx(AudioDeviceId(device))
        await stream.start()
    return stream


def _real_sd(**kw):
    """Both attempts fail as in the real run: the same Invalid device error."""
    return FakeSd(
        exclusive_error=_real_refusal(),
        shared_error=_real_refusal(),
        refuse_shared=True,
        **kw,
    )


@pytest.mark.parametrize("direction", ["rx", "tx"])
async def test_the_real_run_refusal_raises_the_in_use_error(direction):
    sd = _real_sd()
    backend = _backend(sd)
    stream = (
        backend.open_rx(AudioDeviceId(WASAPI_DEVICE))
        if direction == "rx"
        else backend.open_tx(AudioDeviceId(WASAPI_DEVICE))
    )
    with pytest.raises(AudioDeviceBusyError) as raised:
        if direction == "rx":
            await stream.start(lambda _pcm: None)
        else:
            await stream.start()
    assert not stream.running
    assert raised.value.device_index == WASAPI_DEVICE
    # The shared failure is the cause; it is the real PortAudio error verbatim.
    assert raised.value.__cause__.args == (REAL_INVALID_DEVICE, -9996)
    assert audio_start_failure_reason(raised.value) == "device_in_use"
    assert [o["extra_settings"].exclusive for o in sd.opened] == [True, False]


@pytest.mark.parametrize("shared", list(_in_use_shared_errors()))
async def test_every_in_use_shape_of_the_shared_failure_raises_the_in_use_error(shared):
    sd = FakeSd(
        exclusive_error=_real_refusal(),
        shared_error=_in_use_shared_errors()[shared],
        refuse_shared=True,
    )
    with pytest.raises(AudioDeviceBusyError):
        await _start(_backend(sd), "rx")


async def test_any_exclusive_open_error_counts_when_the_shared_one_says_in_use():
    sd = FakeSd(
        exclusive_error=OSError("Error opening InputStream: something else"),
        shared_error=_real_refusal(),
        refuse_shared=True,
    )
    with pytest.raises(AudioDeviceBusyError):
        await _start(_backend(sd), "rx")


@pytest.mark.parametrize("refuse_at", ["open", "start"])
async def test_the_refusals_may_come_at_open_or_start(refuse_at):
    with pytest.raises(AudioDeviceBusyError):
        await _start(_backend(_real_sd(refuse_at=refuse_at)), "rx")


@pytest.mark.parametrize("direction", ["rx", "tx"])
async def test_exclusive_refused_but_shared_opens_is_not_the_in_use_error(direction):
    sd = FakeSd(exclusive_error=_real_refusal())
    stream = await _start(_backend(sd), direction)
    assert stream.running and stream.exclusive is False
    await stream.stop()


ACCESS_DENIED = FakePortAudioError(
    "Error opening InputStream: Unanticipated host error [PaErrorCode -9999]",
    -9999,
    ("Windows WASAPI", -2147024891, "Access is denied. (0x80070005)"),
)


@pytest.mark.parametrize("direction", ["rx", "tx"])
@pytest.mark.parametrize(
    "shared",
    [
        FakePortAudioError(
            "Error opening InputStream: Invalid number of channels", -9998
        ),
        FakePortAudioError("Error opening InputStream: Invalid sample rate", -9997),
        OSError("Error opening stream: shared refused"),
    ],
    ids=["channels", "sample-rate", "plain-oserror"],
)
async def test_other_shared_failures_keep_their_own_error(shared, direction):
    sd = FakeSd(
        exclusive_error=_real_refusal(), shared_error=shared, refuse_shared=True
    )
    with pytest.raises(type(shared)) as raised:
        await _start(_backend(sd), direction)
    assert raised.value is shared
    assert audio_start_failure_reason(raised.value) == "other"


async def test_access_denied_on_both_attempts_stays_the_old_error():
    sd = FakeSd(
        exclusive_error=ACCESS_DENIED, shared_error=ACCESS_DENIED, refuse_shared=True
    )
    with pytest.raises(FakePortAudioError) as raised:
        await _start(_backend(sd), "rx")
    assert raised.value is ACCESS_DENIED
    # The open layer is unchanged (the raw refusal still propagates, never a
    # holder error); only the start-failure category moved (P22: see
    # tests/test_audio_access_denied_p22.py).
    assert audio_start_failure_reason(raised.value) == "device_access_denied"


@pytest.mark.parametrize("direction", ["rx", "tx"])
async def test_invalid_device_for_a_device_that_no_longer_enumerates_stays_old(
    direction,
):
    sd = _real_sd(unplugged=(WASAPI_DEVICE,))
    with pytest.raises(FakePortAudioError) as raised:
        await _start(_backend(sd), direction)
    assert not isinstance(raised.value, AudioDeviceBusyError)
    assert raised.value.args == (REAL_INVALID_DEVICE, -9996)
    assert audio_start_failure_reason(raised.value) == "other"


async def test_invalid_device_for_a_device_without_channels_stays_old():
    sd = _real_sd()
    original = sd.query_devices

    def no_inputs(index):
        return {**original(index), "max_input_channels": 0}

    sd.query_devices = no_inputs  # type: ignore[method-assign]
    with pytest.raises(FakePortAudioError) as raised:
        await _start(_backend(sd), "rx")
    assert not isinstance(raised.value, AudioDeviceBusyError)


@pytest.mark.parametrize(
    "capture_mode,device",
    [("shared", WASAPI_DEVICE), ("shared", MME_DEVICE), (EXCLUSIVE, MME_DEVICE)],
)
async def test_plain_open_failures_are_unchanged(monkeypatch, capture_mode, device):
    monkeypatch.setattr("rigplane.audio.backend.sys.platform", "darwin")
    sd = FakeSd(shared_error=_real_refusal(), refuse_shared=True)
    with pytest.raises(FakePortAudioError) as raised:
        await _start(_backend(sd, capture_mode), "rx", device)
    assert not isinstance(raised.value, AudioDeviceBusyError)


@pytest.fixture
def no_windows_com(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "rigplane.audio.backend._WindowsMtaLease.acquire", lambda _self: None
    )
    monkeypatch.setattr(
        "rigplane.audio.backend._WindowsMtaLease.release", lambda _self: None
    )
    monkeypatch.setattr("rigplane.audio.usb_driver._portaudio_worker_com", nullcontext)


@pytest.mark.parametrize("model", ["IC-7300", "IC-7610"])
@pytest.mark.parametrize("holder", [r"C:\Apps\wsjtx.exe", None])
@pytest.mark.parametrize("refuse_at", ["open", "start"])
async def test_windows_shared_capture_busy_through_driver(
    monkeypatch, no_windows_com, model, holder, refuse_at
):
    monkeypatch.setattr("rigplane.audio.backend.sys.platform", "win32")
    sd = FakeSd(shared_error=_real_refusal(), refuse_shared=True, refuse_at=refuse_at)
    portaudio = _backend(sd, "shared")
    portaudio._capture_policy.holder_lookup = _lookup_returning(holder)
    backend = _backend_whose_rx_open_is_busy()
    backend.block_rx_open = None
    backend.open_rx = portaudio.open_rx  # type: ignore[method-assign,assignment]
    driver = UsbAudioDriver(
        backend=backend, usb_identity=get_radio_profile(model).usb_identity
    )
    with pytest.raises(AudioDeviceBusyError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert audio_start_failure_reason(raised.value) == "device_in_use"
    assert raised.value.holder == ("wsjtx.exe" if holder else None)
    assert len(sd.opened) == 1


@pytest.mark.parametrize("direction", ["rx", "tx"])
@pytest.mark.parametrize("error", [ACCESS_DENIED, OSError("other failure")])
async def test_windows_shared_other_errors_are_unchanged(
    monkeypatch, no_windows_com, direction, error
):
    monkeypatch.setattr("rigplane.audio.backend.sys.platform", "win32")
    sd = FakeSd(shared_error=error, refuse_shared=True)
    with pytest.raises(type(error)) as raised:
        await _start(_backend(sd, "shared"), direction)
    assert raised.value is error


async def test_windows_shared_tx_busy_is_unchanged(monkeypatch, no_windows_com):
    monkeypatch.setattr("rigplane.audio.backend.sys.platform", "win32")
    error = _real_refusal()
    sd = FakeSd(shared_error=error, refuse_shared=True)
    with pytest.raises(FakePortAudioError) as raised:
        await _start(_backend(sd, "shared"), "tx")
    assert raised.value is error


async def test_the_in_use_refusal_logs_one_fallback_line_per_device(caplog):
    backend = _backend(_real_sd())
    with caplog.at_level(logging.WARNING, logger=_BACKEND_LOGGER):
        for _ in range(3):
            with pytest.raises(AudioDeviceBusyError):
                await _start(backend, "rx")
    fallbacks = [
        r.getMessage()
        for r in caplog.records
        if r.name == _BACKEND_LOGGER and "exclusive open" in r.getMessage()
    ]
    assert len(fallbacks) == 1
    assert REAL_INVALID_DEVICE in fallbacks[0]


# --- through the driver ------------------------------------------------------


def _backend_whose_rx_open_is_busy():
    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(1),
                name="USB Audio CODEC",
                input_channels=1,
                output_channels=1,
                default_samplerate=48_000,
                is_default_input=True,
                is_default_output=True,
            )
        ]
    )

    def busy():
        raise AudioDeviceBusyError("busy", device_index=1)

    backend.block_rx_open = busy
    return backend


async def test_driver_start_failure_carries_the_device_in_use_category():
    driver = UsbAudioDriver(backend=_backend_whose_rx_open_is_busy())
    with pytest.raises(AudioDeviceBusyError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert audio_start_failure_reason(raised.value) == "device_in_use"
    assert driver.rx_running is False


async def test_a_retry_after_the_holder_left_opens_the_device():
    backend = _backend_whose_rx_open_is_busy()
    driver = UsbAudioDriver(backend=backend)
    with pytest.raises(AudioDeviceBusyError):
        await driver.start_rx(lambda _frame: None)
    backend.block_rx_open = None
    await driver.start_rx(lambda _frame: None)
    assert driver.rx_running is True
    await driver.stop_rx()


def test_the_category_is_one_of_the_publishable_reasons():
    from typing import get_args

    from rigplane.audio.usb_driver import AudioStartFailureReason

    assert "device_in_use" in get_args(AudioStartFailureReason)


# --- the holder-name seam (production lookup returns None for now) ----------


def _held(exe, pid=100, holder_class="other"):
    """A holder answer built from the producer's own type."""
    return HolderInfo(exe=exe, pid=pid, holder_class=holder_class)


def _lookup_returning(value):
    """A holder lookup answering *value*: an exe (path or name) held by pid
    100, or ``None`` for nothing found."""
    calls: list[str] = []

    def lookup(device_name: str):
        calls.append(device_name)
        return _held(value) if value else UNKNOWN_HOLDER

    lookup.calls = calls  # type: ignore[attr-defined]
    return lookup


async def _busy_with_lookup(lookup, *, timeout=None):
    backend = _backend(_real_sd())
    policy = backend._capture_policy
    policy.holder_lookup = lookup
    if timeout is not None:
        policy.holder_timeout_s = timeout
    with pytest.raises(AudioDeviceBusyError) as raised:
        await _start(backend, "rx")
    return raised.value


async def test_holder_name_found_is_exposed_and_logged_as_the_exe_name_only(caplog):
    lookup = _lookup_returning(r"C:\Users\someone\AppData\Local\WSJT-X\wsjtx.exe")
    with caplog.at_level(logging.WARNING, logger=_BACKEND_LOGGER):
        error = await _busy_with_lookup(lookup)
    assert error.holder == "wsjtx.exe"
    assert lookup.calls == ["Microphone (USB Audio CODEC)"]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "wsjtx.exe" in text
    assert "someone" not in text and "AppData" not in text


@pytest.mark.parametrize("value", [None, "", "   ", "\\", "C:\\"])
async def test_holder_name_not_found_gives_no_name(value):
    error = await _busy_with_lookup(_lookup_returning(value))
    assert error.holder is None


async def test_a_raising_holder_lookup_never_breaks_the_failure():
    def boom(_device_name):
        raise OSError("registry unavailable at C:\\Users\\someone")

    error = await _busy_with_lookup(boom)
    assert isinstance(error, AudioDeviceBusyError)
    assert error.holder is None


async def test_a_slow_holder_lookup_is_abandoned_after_its_bound():
    """The refusal comes out while the lookup is still blocked, and the
    answer it would give is never used. That answer is a valid ``HolderInfo``:
    had the open waited for it, the error would name its executable."""
    release = threading.Event()
    answered = threading.Event()

    def slow(_device_name):
        release.wait(5)
        answered.set()
        return _held("late.exe")

    try:
        error = await _busy_with_lookup(slow, timeout=0.05)
        assert error.holder is None
        assert error.facts.holder == UNKNOWN_HOLDER
        # Raised while the lookup was still blocked, before it answered.
        assert not answered.is_set()
    finally:
        release.set()


async def test_the_lookup_is_not_asked_when_the_open_is_not_a_busy_refusal():
    lookup = _lookup_returning("wsjtx.exe")
    sd = FakeSd(
        exclusive_error=_real_refusal(),
        shared_error=FakePortAudioError("Invalid number of channels", -9998),
        refuse_shared=True,
    )
    backend = _backend(sd)
    backend._capture_policy.holder_lookup = lookup
    with pytest.raises(FakePortAudioError):
        await _start(backend, "rx")
    assert lookup.calls == []


# --- _windows_audio_sessions._enumerate (MOR-4041) -------------------------
#
# The COM walk is faked at its module seams: CoCreateInstance, the interface
# wrapper, the friendly-name read and the per-endpoint session listing. The
# selection logic under test — which endpoint's sessions are reported — runs
# for real.


class _FakeEndpoint:
    def __init__(self, name: str, sessions: list[tuple[int, int, bool]]):
        self.name = name
        self.sessions = sessions

    def release(self) -> None:
        pass


class _FakeCollection:
    def __init__(self, endpoints: list[_FakeEndpoint]):
        self._endpoints = endpoints

    def call(self, slot: int, argtypes: tuple, out) -> int:
        # The production count call passes ``byref(count)``: a byref object
        # takes no attribute writes, so write through the pointer, as the
        # real vtable function would (the cast pattern of
        # tests/test_usb_audio_close_ownership.py).
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint))[0] = len(self._endpoints)
        return 0

    def child(self, slot: int, argtypes: tuple, index: int) -> _FakeEndpoint:
        return self._endpoints[index]

    def release(self) -> None:
        pass


class _FakeEnumerator:
    def __init__(self, collection: _FakeCollection):
        self._collection = collection

    def child(self, slot: int, argtypes: tuple, *args) -> _FakeCollection:
        return self._collection

    def release(self) -> None:
        pass


class _FakeOle32:
    @staticmethod
    def CoCreateInstance(*args) -> int:
        return 0  # S_OK


def _fake_com(monkeypatch: pytest.MonkeyPatch, endpoints: list[_FakeEndpoint]) -> None:
    enumerator = _FakeEnumerator(_FakeCollection(endpoints))
    monkeypatch.setattr(_windows_audio_sessions, "ctypes", _FakeCtypes())
    monkeypatch.setattr(_windows_audio_sessions, "_Interface", lambda _p: enumerator)
    monkeypatch.setattr(_windows_audio_sessions, "_friendly_name", lambda d: d.name)
    monkeypatch.setattr(
        _windows_audio_sessions, "_endpoint_sessions", lambda d: list(d.sessions)
    )


class _FakeCtypes:
    """The only ``ctypes`` attribute ``_enumerate`` touches off Windows."""

    WinDLL = staticmethod(lambda _name: _FakeOle32())


_NAME = "Microphone (USB Audio CODEC)"


def test_the_only_matching_endpoint_reports_its_sessions(monkeypatch):
    _fake_com(
        monkeypatch,
        [
            _FakeEndpoint("Headset Microphone", [(7, 1, False)]),
            _FakeEndpoint(_NAME, [(100, 1, False)]),
        ],
    )
    assert _windows_audio_sessions._enumerate(_NAME) == [(100, 1, False)]


def test_two_active_endpoints_with_one_name_report_no_sessions(monkeypatch):
    """MOR-4041: two ACTIVE capture endpoints with the same friendly name —
    a session cannot be attributed to the one PortAudio named, and merging
    them would let ``pick_holder`` name a program holding the OTHER
    endpoint. The enumeration reports nothing, so the in-use refusal keeps
    its generic wording instead of a wrong program name."""
    _fake_com(
        monkeypatch,
        [
            _FakeEndpoint(_NAME, [(100, 1, False)]),
            _FakeEndpoint("Headset Microphone", [(7, 1, False)]),
            _FakeEndpoint(" microphone (USB audio codec) ", [(101, 1, False)]),
        ],
    )
    assert _windows_audio_sessions._enumerate(_NAME) is None


async def test_the_lookup_is_only_asked_for_the_capture_direction():
    lookup = _lookup_returning("wsjtx.exe")
    backend = _backend(_real_sd())
    backend._capture_policy.holder_lookup = lookup
    with pytest.raises(AudioDeviceBusyError) as raised:
        await _start(backend, "tx")
    assert lookup.calls == []
    assert raised.value.holder is None


# --- MOR-5628: the refusal says what was opened, how, why and by whom ----------
#
# The same shared audio path serves every radio: the facts do not depend on the
# profile, so they are pinned for several (the MOR-4030 pair and the Yaesu
# FTX-1). The fake backend's device carries the WASAPI index so the
# exclusive-then-shared path is the real one.

_MODELS = ["IC-7300", "IC-7610", "FTX-1"]
# The real sounddevice shape: the message names the PaErrorCode, and the
# code is the exception's own argument.
_DEVICE_UNAVAILABLE = FakePortAudioError(
    "Error opening InputStream: Device unavailable [PaErrorCode -9985]", -9985
)
_HOST_IN_USE = _in_use_shared_errors()["host-error-in-use"]


def _fake_backend_whose_device(device: int) -> FakeAudioBackend:
    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(device),
                name="USB Audio CODEC",
                input_channels=1,
                output_channels=1,
                default_samplerate=48_000,
                is_default_input=True,
                is_default_output=True,
            )
        ]
    )
    backend.block_rx_open = None
    return backend


async def _busy_through_driver(model, sd, capture_mode, holder):
    """Start RX through the real PortAudio open layer and the real driver."""
    portaudio = _backend(sd, capture_mode)
    portaudio._capture_policy.holder_lookup = lambda _name: holder
    backend = _fake_backend_whose_device(WASAPI_DEVICE)
    backend.open_rx = portaudio.open_rx  # type: ignore[method-assign,assignment]
    driver = UsbAudioDriver(
        backend=backend, usb_identity=get_radio_profile(model).usb_identity
    )
    with pytest.raises(AudioDeviceBusyError) as raised:
        await driver.start_rx(lambda _frame: None)
    return raised.value


@pytest.mark.parametrize("model", _MODELS)
@pytest.mark.parametrize(
    "capture_mode,both_refused,failed_mode,opened",
    [
        (EXCLUSIVE, True, "shared", [True, False]),
        ("shared", False, "shared", [None]),
    ],
    ids=["exclusive-then-shared", "shared-only"],
)
@pytest.mark.parametrize(
    "holder",
    [
        _held("rigplane-pro.exe", 3100, "rigplane"),
        _held("rigplane.exe", os.getpid(), "self"),
        _held("wsjtx.exe", 100),
        UNKNOWN_HOLDER,
    ],
    ids=["stale-pro", "this-core", "other-program", "nothing-found"],
)
async def test_the_in_use_refusal_says_what_was_opened_how_and_by_whom(
    monkeypatch,
    no_windows_com,
    model,
    capture_mode,
    both_refused,
    failed_mode,
    opened,
    holder,
):
    """Fails on the old code: ``facts`` did not exist."""
    monkeypatch.setattr("rigplane.audio.backend.sys.platform", "win32")
    sd = FakeSd(
        exclusive_error=_real_refusal() if both_refused else None,
        shared_error=_DEVICE_UNAVAILABLE,
        refuse_shared=True,
    )
    error = await _busy_through_driver(model, sd, capture_mode, holder)
    assert error.device_index == WASAPI_DEVICE
    # The old reader keeps its bare executable name.
    assert error.holder == holder.exe
    assert error.facts == AudioBusyFacts(
        endpoint_name="Microphone (USB Audio CODEC)",
        endpoint_index=WASAPI_DEVICE,
        requested_mode=capture_mode,
        failed_mode=failed_mode,
        os_error=AudioOsError(
            -9985, "Error opening InputStream: Device unavailable [PaErrorCode -9985]"
        ),
        holder=holder,
    )
    # The mode reported is the open that failed last, as the fake saw them.
    assert [
        o["extra_settings"].exclusive if o.get("extra_settings") is not None else None
        for o in sd.opened
    ] == opened
    detail = classify_audio_start_failure(error)
    assert detail.reason == "device_in_use"
    assert detail.busy is error.facts
    assert detail.holder == error.holder


@pytest.mark.parametrize("model", _MODELS)
@pytest.mark.parametrize(
    "shared,os_error",
    [
        (_real_refusal(), AudioOsError(-9996, REAL_INVALID_DEVICE)),
        (
            _DEVICE_UNAVAILABLE,
            AudioOsError(
                -9985,
                "Error opening InputStream: Device unavailable [PaErrorCode -9985]",
            ),
        ),
        (
            _HOST_IN_USE,
            AudioOsError(-2004287478, "AUDCLNT_E_DEVICE_IN_USE (0x8889000A)"),
        ),
    ],
    ids=["real-invalid-device", "pa-device-unavailable", "wasapi-hresult"],
)
async def test_the_in_use_refusal_carries_the_raw_code_and_text_of_the_last_refusal(
    monkeypatch, no_windows_com, model, shared, os_error
):
    """PortAudio's own code, or the WASAPI HRESULT when PortAudio only said
    "unanticipated host error". The exclusive refusal's code is not reported:
    the shared one decided in-use."""
    sd = FakeSd(
        exclusive_error=_real_refusal(), shared_error=shared, refuse_shared=True
    )
    error = await _busy_through_driver(model, sd, EXCLUSIVE, _held("obs64.exe"))
    assert error.facts.os_error == os_error
    assert error.facts.failed_mode == "shared"
    assert error.facts.requested_mode == EXCLUSIVE


async def test_a_refusal_that_decided_by_text_only_carries_no_code(no_windows_com):
    """No code said "in use", so none is invented: ``osError`` is omitted."""
    refused = OSError("Error opening InputStream: device is in use")
    sd = FakeSd(
        exclusive_error=_real_refusal(), shared_error=refused, refuse_shared=True
    )
    error = await _busy_through_driver("IC-7300", sd, EXCLUSIVE, UNKNOWN_HOLDER)
    assert error.facts is not None and error.facts.os_error is None


def test_the_raw_error_is_read_from_the_portaudio_error_shape_only():
    host = ("Windows WASAPI", -2004287478, "AUDCLNT_E_DEVICE_IN_USE (0x8889000A)")
    assert _in_use_os_error(FakePortAudioError(REAL_INVALID_DEVICE, -9996)) == (
        AudioOsError(-9996, REAL_INVALID_DEVICE)
    )
    assert _in_use_os_error(
        FakePortAudioError("Unanticipated host error", -9999, host)
    ) == (AudioOsError(-2004287478, "AUDCLNT_E_DEVICE_IN_USE (0x8889000A)"))
    for not_a_code in (
        OSError("device is in use"),
        FakePortAudioError("Unanticipated host error"),
        FakePortAudioError("Unanticipated host error", True),
        FakePortAudioError("Unanticipated host error", -9999, ("Windows WASAPI",)),
        ACCESS_DENIED,
    ):
        assert _in_use_os_error(not_a_code) is None


async def test_the_in_use_log_line_says_the_endpoint_the_mode_the_code_and_the_class(
    caplog,
):
    lookup = _lookup_returning("rigplane-pro.exe")
    portaudio = _backend(_real_sd())
    portaudio._capture_policy.holder_lookup = lookup
    with caplog.at_level(logging.WARNING, logger=_BACKEND_LOGGER):
        with pytest.raises(AudioDeviceBusyError):
            await _start(portaudio, "rx")
    lines = [r.getMessage() for r in caplog.records if "is in use by" in r.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    for fact in (
        "[19]",
        "Microphone (USB Audio CODEC)",
        "rigplane-pro.exe",
        "holder class: other",
        "requested mode exclusive-preferred",
        "shared open refused",
        "error -9996",
        REAL_INVALID_DEVICE,
    ):
        assert fact in line


async def test_the_in_use_log_line_says_when_no_code_or_holder_is_known(caplog):
    portaudio = _backend(_real_sd())
    portaudio._capture_policy.holder_lookup = _lookup_returning(None)
    with caplog.at_level(logging.WARNING, logger=_BACKEND_LOGGER):
        with pytest.raises(AudioDeviceBusyError) as raised:
            await _start(portaudio, "rx")
    assert raised.value.facts is not None
    assert raised.value.facts.holder == UNKNOWN_HOLDER
    line = next(
        r.getMessage() for r in caplog.records if "is in use by" in r.getMessage()
    )
    assert "another program [holder class: unknown]" in line
    assert "error -9996" in line


async def test_a_tx_in_use_refusal_carries_the_facts_but_no_holder(no_windows_com):
    backend = _backend(_real_sd())
    backend._capture_policy.holder_lookup = _lookup_returning("wsjtx.exe")
    with pytest.raises(AudioDeviceBusyError) as raised:
        await _start(backend, "tx")
    assert raised.value.facts == AudioBusyFacts(
        endpoint_name="Microphone (USB Audio CODEC)",
        endpoint_index=WASAPI_DEVICE,
        requested_mode=EXCLUSIVE,
        failed_mode="shared",
        os_error=AudioOsError(-9996, REAL_INVALID_DEVICE),
        holder=UNKNOWN_HOLDER,
    )
