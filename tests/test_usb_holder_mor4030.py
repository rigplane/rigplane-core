"""MOR-4030: naming the program that holds the radio's audio input.

``find_holder`` enumerates the audio sessions of the capture endpoint
(``IAudioSessionManager2``, verified on a real Windows host for exclusive,
MME shared and WASAPI shared holders) and resolves the holding process to its
executable FILE name. These tests drive the selection logic and the guards with
fakes; the COM calls themselves only run on Windows.

MOR-5628: the holder is a typed record — executable file name, pid and a class
(``self``, ``rigplane``, ``other`` or ``unknown``) — and our own process is no
longer skipped: a stale RigPlane process, or this one, holding the endpoint is
reported as what it is.
"""

from __future__ import annotations

import os
import threading
import time
from typing import get_args

import pytest

from rigplane.audio import _usb_holder
from rigplane.audio._usb_holder import (
    HOLDER_LOOKUP_TIMEOUT_S,
    RIGPLANE_EXE_NAMES,
    UNKNOWN_HOLDER,
    AudioSession,
    HolderClass,
    HolderInfo,
    find_holder,
    holder_info,
    pick_holder,
)

OWN_PID = 4242
ACTIVE = 1
INACTIVE = 0
EXPIRED = 2


def _session(pid, *, state=ACTIVE, system=False):
    return AudioSession(pid=pid, state=state, system_sounds=system)


def _resolve(table):
    def resolve(pid):
        value = table[pid]
        if isinstance(value, BaseException):
            raise value
        return value

    return resolve


def _held(exe, pid, holder_class="other"):
    return HolderInfo(exe=exe, pid=pid, holder_class=holder_class)


# --- pick_holder: who holds, and what class it is ---------------------------


def test_the_holder_is_the_exe_name_of_the_active_session():
    resolve = _resolve({100: "wsjtx.exe"})
    assert pick_holder([_session(100)], OWN_PID, resolve) == _held("wsjtx.exe", 100)


def test_a_path_is_reduced_to_the_exe_file_name():
    resolve = _resolve({100: r"C:\Program Files\WSJT-X\wsjtx.exe"})
    held = pick_holder([_session(100)], OWN_PID, resolve)
    assert held.exe == "wsjtx.exe"
    assert "Program Files" not in repr(held)


def test_no_sessions_gives_the_unknown_holder():
    assert pick_holder([], OWN_PID, _resolve({})) == UNKNOWN_HOLDER
    assert UNKNOWN_HOLDER == HolderInfo(None, None, "unknown")


@pytest.mark.parametrize("exe", ["rigplane.exe", "python.exe", None])
def test_our_own_process_is_reported_as_self_not_skipped(exe):
    """MOR-5628: this process holding the endpoint is a fact, not noise. Fails
    on the old code, which skipped our own pid and named the next session."""
    resolve = _resolve({OWN_PID: exe or "rigplane.exe", 100: "wsjtx.exe"})
    assert pick_holder([_session(OWN_PID)], OWN_PID, resolve) == _held(
        exe or "rigplane.exe", OWN_PID, "self"
    )
    # OS order still decides when another program is active too.
    assert pick_holder([_session(OWN_PID), _session(100)], OWN_PID, resolve) == _held(
        exe or "rigplane.exe", OWN_PID, "self"
    )


@pytest.mark.parametrize(
    "exe",
    [
        "rigplane-pro.exe",
        "rigplane-pro-tauri.exe",
        r"C:\Users\someone\AppData\Local\RigPlane\rigplane-pro.exe",
        "RIGPLANE.EXE",
        "RigPlane",
    ],
)
def test_another_rigplane_process_is_classified_rigplane_from_its_exe_name(exe):
    """MOR-5628: a stale Core or a second Pro, by its executable file name,
    case-insensitive; the published name is the file name only."""
    held = pick_holder([_session(3100)], OWN_PID, _resolve({3100: exe}))
    assert held.holder_class == "rigplane"
    assert held.pid == 3100
    assert held.exe == exe.replace("\\", "/").rsplit("/", 1)[-1]


def test_a_stale_rigplane_core_beside_a_foreign_program_keeps_the_os_order():
    sessions = [_session(100), _session(3100)]
    resolve = _resolve({100: "wsjtx.exe", 3100: "rigplane.exe"})
    assert pick_holder(sessions, OWN_PID, resolve) == _held("wsjtx.exe", 100)
    assert pick_holder(sessions[::-1], OWN_PID, resolve) == _held(
        "rigplane.exe", 3100, "rigplane"
    )


def test_a_lookalike_name_is_another_program():
    resolve = _resolve({100: "rigplane-helper.exe", 101: "notrigplane.exe"})
    assert pick_holder([_session(100)], OWN_PID, resolve).holder_class == "other"
    assert pick_holder([_session(101)], OWN_PID, resolve).holder_class == "other"


def test_the_rigplane_names_are_the_core_and_pro_executables():
    assert RIGPLANE_EXE_NAMES == {
        name.casefold()
        for name in (
            "rigplane",
            "rigplane.exe",
            "rigplane-pro",
            "rigplane-pro.exe",
            "rigplane-pro-tauri",
            "rigplane-pro-tauri.exe",
        )
    }


def test_the_holder_class_is_a_closed_vocabulary():
    assert set(get_args(HolderClass)) == {"self", "rigplane", "other", "unknown"}


def test_the_system_sounds_session_and_pid_zero_are_not_holders():
    resolve = _resolve({0: "System", 7: "audiodg.exe", 100: "obs64.exe"})
    sessions = [_session(0), _session(7, system=True), _session(100)]
    assert pick_holder(sessions, OWN_PID, resolve) == _held("obs64.exe", 100)
    assert pick_holder(sessions[:2], OWN_PID, resolve) == UNKNOWN_HOLDER


@pytest.mark.parametrize("state", [INACTIVE, EXPIRED])
def test_only_an_active_session_holds_the_device(state):
    resolve = _resolve({100: "wsjtx.exe"})
    assert pick_holder([_session(100, state=state)], OWN_PID, resolve) == UNKNOWN_HOLDER
    # An inactive own session is not "self" holding the device either.
    assert (
        pick_holder([_session(OWN_PID, state=state)], OWN_PID, resolve)
        == UNKNOWN_HOLDER
    )


def test_an_unresolvable_process_falls_through_to_the_next_session():
    resolve = _resolve(
        {100: None, 101: OSError("access denied"), 102: "", 103: "flrig.exe"}
    )
    sessions = [_session(pid) for pid in (100, 101, 102, 103)]
    assert pick_holder(sessions, OWN_PID, resolve) == _held("flrig.exe", 103)
    # Nothing resolved: unknown, with no pid or name guessed.
    assert pick_holder(sessions[:3], OWN_PID, resolve) == UNKNOWN_HOLDER


def test_an_unresolvable_own_process_is_not_guessed_as_self():
    resolve = _resolve({OWN_PID: None})
    assert pick_holder([_session(OWN_PID)], OWN_PID, resolve) == UNKNOWN_HOLDER


# --- find_holder ------------------------------------------------------


@pytest.fixture
def on_windows(monkeypatch):
    monkeypatch.setattr(_usb_holder, "_is_windows", lambda: True)
    monkeypatch.setattr(os, "getpid", lambda: OWN_PID)


def test_find_holder_asks_for_the_capture_endpoint_of_the_device(
    monkeypatch, on_windows
):
    seen = []

    def list_sessions(device_name):
        seen.append(device_name)
        return [_session(OWN_PID), _session(100)]

    monkeypatch.setattr(_usb_holder, "_list_capture_sessions", list_sessions)
    monkeypatch.setattr(
        _usb_holder,
        "_process_exe_name",
        lambda pid: {100: "wsjtx.exe"}.get(pid, "rigplane.exe"),
    )
    assert find_holder("Microphone (USB Audio CODEC)") == _held(
        "rigplane.exe", OWN_PID, "self"
    )
    assert seen == ["Microphone (USB Audio CODEC)"]


def test_find_holder_is_never_called_off_windows(monkeypatch):
    monkeypatch.setattr(_usb_holder, "_is_windows", lambda: False)

    def boom(*_args):
        raise AssertionError("the COM lookup must not run off Windows")

    monkeypatch.setattr(_usb_holder, "_list_capture_sessions", boom)
    monkeypatch.setattr(_usb_holder, "_process_exe_name", boom)
    assert find_holder("Microphone (USB Audio CODEC)") == UNKNOWN_HOLDER


@pytest.mark.parametrize("broken", [OSError(r"COM failed at C:\Users\someone"), None])
def test_find_holder_says_unknown_on_every_failure(monkeypatch, on_windows, broken):
    def failing(_device_name):
        if isinstance(broken, BaseException):
            raise broken
        return broken

    monkeypatch.setattr(_usb_holder, "_list_capture_sessions", failing)
    assert find_holder("Microphone (USB Audio CODEC)") == UNKNOWN_HOLDER


def test_the_default_bound_is_at_most_half_a_second():
    assert HOLDER_LOOKUP_TIMEOUT_S <= 0.5


@pytest.mark.realtime(
    reason="the lookup is abandoned on a real daemon thread after a real bound"
)
def test_a_slow_find_holder_is_abandoned_within_its_bound(monkeypatch, on_windows):
    release = threading.Event()

    def slow(_name):
        release.wait(5)
        return [_session(100)]

    monkeypatch.setattr(_usb_holder, "_list_capture_sessions", slow)
    monkeypatch.setattr(_usb_holder, "_process_exe_name", lambda _pid: "late.exe")
    started = time.monotonic()
    try:
        assert holder_info(find_holder, "x", 0.05) == UNKNOWN_HOLDER
        assert time.monotonic() - started < 1.0
    finally:
        release.set()


# --- holder_info: the bounded seam the open layer uses ---------------------


def test_holder_info_publishes_the_file_name_and_the_class_never_a_path():
    answer = HolderInfo(
        exe=r"C:\Users\someone\AppData\Local\RigPlane\rigplane-pro.exe",
        pid=3100,
        holder_class="rigplane",
    )
    assert holder_info(lambda _name: answer, "x") == _held(
        "rigplane-pro.exe", 3100, "rigplane"
    )


@pytest.mark.parametrize("value", [None, "", "   ", "\\", "C:\\"])
def test_holder_info_gives_unknown_when_nothing_usable_was_found(value):
    answer = HolderInfo(exe=value, pid=100, holder_class="other")
    assert holder_info(lambda _name: answer, "x") == UNKNOWN_HOLDER


def test_a_raising_or_slow_lookup_gives_unknown():
    def boom(_device_name):
        raise OSError("registry unavailable at C:\\Users\\someone")

    release = threading.Event()

    def slow(_device_name):
        release.wait(5)
        return _held("late.exe", 100)

    try:
        assert holder_info(boom, "x") == UNKNOWN_HOLDER
        assert holder_info(slow, "x", 0.05) == UNKNOWN_HOLDER
    finally:
        release.set()


def test_the_com_layer_is_inert_off_windows():
    if _usb_holder._is_windows():
        pytest.skip("Windows runs the real COM layer")
    from rigplane.audio import _windows_audio_sessions

    with pytest.raises(OSError):
        _windows_audio_sessions.capture_sessions("Microphone (USB Audio CODEC)")
