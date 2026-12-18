"""Best-effort facts about the program that holds a Windows audio endpoint
(MOR-4030, MOR-5628).

Used only to enrich the one "the radio's audio input is in use by another
program" refusal. It can never decide whether audio opens: callers get the
``unknown`` holder (the generic wording) on any trouble, and a lookup that
runs past its bound is abandoned. Only the executable's file name ever leaves
this module, never a path or a user name.

The mechanism, verified on a real Windows host for exclusive, MME shared and
WASAPI shared holders: ``IAudioSessionManager2`` lists the sessions of the
capture endpoint (``_windows_audio_sessions``), and the holder is the process
of the first active session that is not the system sounds, in OS order — our
own process included, so a stale RigPlane process (or this one) is reported
as what it is instead of being skipped (MOR-5628). It works from the holder's
own interactive Windows session; a holder in another user's session, an
elevated or packaged (Store) program, or a WDM-KS holder gives no name.
"""

from __future__ import annotations

import logging
import os
import platform
import threading
from dataclasses import dataclass
from typing import Callable, Literal

logger = logging.getLogger(__name__)

HolderClass = Literal["self", "rigplane", "other", "unknown"]
"""Who the holder is. ``self``: this process. ``rigplane``: another RigPlane
process (a stale Core or a second Pro), by its executable file name. ``other``:
another program. ``unknown``: the lookup failed, is not available on this OS,
or found no active session. Never guessed."""

RIGPLANE_EXE_NAMES = frozenset(
    {
        "rigplane",
        "rigplane.exe",
        "rigplane-pro",
        "rigplane-pro.exe",
        "rigplane-pro-tauri",
        "rigplane-pro-tauri.exe",
    }
)
"""The executable file names of RigPlane's own processes (lower case): Core's
entry points and the Pro sidecar and launcher."""

HOLDER_LOOKUP_TIMEOUT_S = 0.5

_SESSION_ACTIVE = 1
"""AudioSessionState value of a session that is using the endpoint right now."""


@dataclass(frozen=True, slots=True)
class AudioSession:
    """One program's audio session on an endpoint."""

    pid: int
    state: int
    system_sounds: bool


@dataclass(frozen=True, slots=True)
class HolderInfo:
    """What is known about the program holding the endpoint (MOR-5628).

    ``exe`` is the executable's file name, never a path or a user name, and
    ``pid`` its process id; both are ``None`` when no session could be
    resolved. ``holder_class`` is one of :data:`HolderClass`.
    """

    exe: str | None
    pid: int | None
    holder_class: HolderClass


UNKNOWN_HOLDER = HolderInfo(exe=None, pid=None, holder_class="unknown")
"""Nothing is known: the generic wording, with the class saying so."""

HolderLookup = Callable[[str], HolderInfo]
"""Takes the PortAudio device name of the endpoint, returns what is known
about its holder."""


def _is_windows() -> bool:
    return platform.system() == "Windows"


def _list_capture_sessions(device_name: str) -> list[AudioSession] | None:
    """The sessions of the capture endpoint named *device_name*, or None."""
    from ._windows_audio_sessions import capture_sessions

    rows = capture_sessions(device_name)
    if rows is None:
        return None
    return [AudioSession(pid, state, system) for pid, state, system in rows]


def _process_exe_name(pid: int) -> str | None:
    from ._windows_audio_sessions import process_image_name

    return process_image_name(pid)


def classify_holder(pid: int, exe: str, own_pid: int) -> HolderClass:
    """The class of the process *pid* whose executable file name is *exe*."""
    if pid == own_pid:
        return "self"
    if exe.casefold() in RIGPLANE_EXE_NAMES:
        return "rigplane"
    return "other"


def pick_holder(
    sessions: list[AudioSession],
    own_pid: int,
    resolve: Callable[[int], str | None],
) -> HolderInfo:
    """The holder among *sessions*, or :data:`UNKNOWN_HOLDER`.

    The first active session that is not the system sounds, in OS order, wins
    — including our own process (class ``self``). Skips pid 0 and sessions
    that are not active; a process that cannot be resolved falls through to
    the next session. Nothing is reordered or guessed: when a RigPlane
    session and another program are both active, OS order decides.
    """
    for session in sessions:
        if (
            session.pid <= 0
            or session.system_sounds
            or session.state != _SESSION_ACTIVE
        ):
            continue
        try:
            name = _exe_name(resolve(session.pid))
        except Exception as exc:
            logger.debug(
                "usb-audio: holder process unresolved (%s)", type(exc).__name__
            )
            continue
        if name:
            return HolderInfo(
                exe=name,
                pid=session.pid,
                holder_class=classify_holder(session.pid, name, own_pid),
            )
    return UNKNOWN_HOLDER


def find_holder(device_name: str) -> HolderInfo:
    """What is known about the program holding the capture endpoint *device_name*.

    Windows only; never raises; :data:`UNKNOWN_HOLDER` when nothing is known.
    Callers bound it (``holder_info``) and call it only when the in-use
    refusal has already fired.
    """
    if not _is_windows():
        return UNKNOWN_HOLDER
    try:
        sessions = _list_capture_sessions(device_name)
        if not sessions:
            return UNKNOWN_HOLDER
        return pick_holder(sessions, os.getpid(), _process_exe_name)
    except Exception as exc:
        logger.debug("usb-audio: holder lookup failed (%s)", type(exc).__name__)
        return UNKNOWN_HOLDER


def _exe_name(value: object) -> str | None:
    """The file name part of *value*, or ``None`` when nothing usable is left."""
    if not isinstance(value, str):
        return None
    name = value.strip().replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name or None


def _published(found: object) -> HolderInfo:
    """The lookup's answer as it may leave this module: the file name only,
    or :data:`UNKNOWN_HOLDER` when the answer is nothing usable."""
    if not isinstance(found, HolderInfo):
        return UNKNOWN_HOLDER
    exe = _exe_name(found.exe)
    if exe is None:
        return UNKNOWN_HOLDER
    pid = found.pid if type(found.pid) is int else None
    return HolderInfo(exe=exe, pid=pid, holder_class=found.holder_class)


def holder_info(
    lookup: HolderLookup, device_name: str, timeout_s: float = HOLDER_LOOKUP_TIMEOUT_S
) -> HolderInfo:
    """Run *lookup* for at most *timeout_s* seconds; never raise.

    The lookup runs on a daemon thread, so a slow one cannot delay the caller
    past the bound (it is abandoned and finishes unattended). Anything that
    goes wrong is :data:`UNKNOWN_HOLDER`.
    """
    found: list[object] = []

    def run() -> None:
        try:
            found.append(lookup(device_name))
        except Exception as exc:
            # The type only: a message could carry a path or a user name.
            logger.debug("usb-audio: holder lookup failed (%s)", type(exc).__name__)

    thread = threading.Thread(target=run, name="rigplane-holder-lookup", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive() or not found:
        return UNKNOWN_HOLDER
    return _published(found[0])
