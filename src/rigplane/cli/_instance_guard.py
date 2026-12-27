"""One rigplane process per radio per computer (single-instance lock).

CLI commands with a LAN or local-serial radio hold the radio's exclusive
session — resident commands (``web``, ``station``, ``serve``) for the life
of the process, one-shot commands for the run. Two such processes on one
computer against one radio fight over that single session, so a second
process for the same explicitly named radio (``--host``/``--serial-port``)
is refused here, before the radio is opened and before any listener binds.
When the radio is not named explicitly, discovery broadcasts or serial
probes run first — the lock identity is unknown until discovery answers —
and the guard is taken once the backend config is built. The rigctld
backend is never guarded: an external rigctld accepts several clients, so
there is no exclusive session to protect. Managed rigctld sessions use the
same exit hint format with a lock protecting the record for the run. A client
that cannot take the hint lock can still start and use the radio.

The OS file lock is the authority: it is released by the OS when the holder
exits, including SIGKILL, so a restart after a crash is never blocked. The
pid written into the lock file is only a hint for the refusal message — a
stale pid is never treated as authority, and no lock file is ever deleted.
A clean shutdown clears the hint (MOR-6200): the next start then knows that
the last process left no transmission of its own behind.

The verdict itself — cleared, or the pid of a holder that did not end
cleanly — is the exit record, a file beside the lock. Every write lands it
as one whole file (a temp file, then ``os.replace``): a process killed while
writing leaves the previous verdict, never a blank record that reads as
"no verdict" and forgets the crash. The lock file is never replaced, so
the OS lock stays where it is.

Two rules go with the record. Versions before it kept the verdict in the
lock file's own content, so a start that finds no record reads it there:
an upgrade keeps the clean verdict of a clean shutdown. And a session
start first empties the old verdict, in the record and in the lock file:
a running session must never be left recorded as clean, so a write that
fails after that, or a process killed after it, leaves "no verdict" — the
recovery side — never the previous clean one.
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import sys
from contextlib import suppress
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

import platformdirs

from rigplane.backends.config import (
    BackendConfig,
    LanBackendConfig,
    RigctldBackendConfig,
    SerialBackendConfig,
    YaesuCatBackendConfig,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

__all__ = [
    "RESIDENT_COMMANDS",
    "ResidentAlreadyRunningError",
    "ResidentLock",
    "acquire_resident_lock",
    "guards_backend",
    "lock_file_for_identity",
    "open_rigctld_exit_record",
    "radio_lock_identity",
]

#: Commands that hold the radio's session for the life of the process.
RESIDENT_COMMANDS: frozenset[str] = frozenset({"web", "station", "serve"})


class ResidentAlreadyRunningError(Exception):
    """Another rigplane process already holds this radio on this computer."""

    def __init__(self, pid: int | None) -> None:
        self.holder_pid = pid
        if pid is None:
            super().__init__(
                "another rigplane process is already serving this radio "
                "on this computer; stop it first"
            )
        else:
            super().__init__(
                f"another rigplane process (pid {pid}) is already serving "
                "this radio on this computer; stop it first"
            )


def guards_backend(config: BackendConfig) -> bool:
    """Whether commands with this backend take the single-instance guard.

    Only backends that hold an exclusive radio session — LAN Icom and local
    serial radios (including yaesu-cat) — are guarded. The rigctld backend
    talks to an external rigctld that accepts several clients, so there is
    no session conflict to prevent.
    """
    return isinstance(
        config, (LanBackendConfig, SerialBackendConfig, YaesuCatBackendConfig)
    )


def radio_lock_identity(config: BackendConfig) -> str:
    """Return the stable lock identity for a backend config.

    LAN radios are keyed by ``host:port`` — the radio's network endpoint,
    which is what owns the radio's single LAN session. Login credentials
    are deliberately excluded: different credentials still reach the same
    radio session. Serial radios are keyed by the real path of the device
    (``os.path.realpath``), so a ``/dev/serial/by-id/…`` symlink and its
    target map to the same lock. Raises ``TypeError`` for backends without
    an exclusive session (rigctld) and for unknown configs.
    """
    if isinstance(config, LanBackendConfig):
        return f"lan:{config.host.strip().lower()}:{config.port}"
    if isinstance(config, (SerialBackendConfig, YaesuCatBackendConfig)):
        return f"serial:{os.path.realpath(config.device.strip())}"
    if isinstance(config, RigctldBackendConfig):
        raise TypeError(
            "rigctld backend takes no resident lock: "
            "an external rigctld accepts several clients"
        )
    raise TypeError(f"unsupported backend config: {type(config).__name__}")


def _default_lock_dir() -> Path:
    """Default lock directory (test seam: tests redirect this per test)."""
    return Path(platformdirs.user_cache_path("rigplane"))


def lock_file_for_identity(
    identity: str, *, cache_dir: str | Path | None = None
) -> Path:
    """Return the lock-file path for a radio identity.

    The file lives under ``platformdirs.user_cache_path("rigplane")`` in a
    ``locks/`` subdirectory, named from the SHA-256 digest of the identity
    (endpoint strings can contain path-unsafe characters, so the raw
    identity is never used as a file name).
    """
    base = Path(cache_dir) if cache_dir is not None else _default_lock_dir()
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return base / "locks" / f"{digest}.lock"


#: Offset of the single guarded byte. The pid hint is written starting at
#: _PID_OFFSET so a refused process can read it without touching the byte
#: another process locked (on Windows, reading a locked byte fails).
_LOCK_BYTE_OFFSET = 0
_PID_OFFSET = 1


def _read_holder_pid(path: Path) -> int | None:
    try:
        with open(path, "rb") as stream:
            stream.seek(_PID_OFFSET)
            raw = stream.read()
    except OSError:
        return None
    try:
        return int(raw.decode("utf-8", errors="replace").strip().split()[0])
    except (ValueError, IndexError):
        return None


def _record_path(lock_path: Path) -> Path:
    """The exit record beside its lock file: ``<digest>.exit`` for ``<digest>.lock``."""
    return lock_path.with_suffix(".exit")


def _read_record(record: Path, handle: BinaryIO) -> bytes:
    """The record's first bytes; the lock file's when no record exists.

    Versions before the record kept the verdict in the lock file itself, so
    the first start after an upgrade reads it there, through this process's
    own handle — which holds the lock, as it did for every version before
    the record. A PID is decimal and fits well within this bound; a longer
    record is not one of ours and reads as invalid below.
    """
    try:
        with open(record, "rb") as stream:
            return stream.read(32)
    except FileNotFoundError:
        handle.seek(0)
        return handle.read(32)


def _replace_record(record: Path, data: bytes) -> None:
    """Land *data* as the whole record: a temp file, then ``os.replace``.

    A process killed anywhere in here leaves either the previous record or
    this one, never a blank one: only :func:`_empty_record` shortens the
    live record, and only to nothing, before a session start.
    """
    temp = record.with_name(record.name + ".tmp")
    with open(temp, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, record)


def _empty_record(handle: BinaryIO, record: Path) -> None:
    """Shorten the old verdict to nothing, in the record and in the lock file.

    Each file is shortened in one step, record first, so a write that fails
    after this, or a process killed after it, leaves "no verdict" — the
    recovery side — never the previous clean one. Best effort: what cannot
    be shortened here is still replaced or rewritten right after, and a
    failure there is logged as before.
    """
    with suppress(OSError):
        os.truncate(record, 0)
    with suppress(OSError):
        handle.truncate(0)


class ResidentLock:
    """A locked per-radio exit record, held until closed or exit."""

    def __init__(
        self, identity: str, path: Path, handle: BinaryIO, *, defer_start: bool = False
    ) -> None:
        self.identity = identity
        self.path = path
        self.record = _record_path(path)
        self.pid = os.getpid()
        self._handle = handle
        self._closed = False
        self._started = not defer_start
        self._previous_exit_clean = _exchange_hint(
            self._handle, self.record, None if defer_start else str(self.pid)
        )

    @property
    def previous_exit_clean(self) -> bool:
        """The last holder marked a clean exit."""
        return self._previous_exit_clean is True

    @property
    def previous_exit_unclean(self) -> bool:
        """There was a record of a holder that did not mark a clean exit."""
        return self._previous_exit_clean is False

    @property
    def closed(self) -> bool:
        return self._closed

    def mark_session_started(self) -> None:
        """Replace the previous hint once the deferred session can use TX."""
        if not self._started:
            _exchange_hint(self._handle, self.record, str(self.pid))
            self._started = True

    def mark_clean_exit(self) -> None:
        """Clear the pid hint; the last step of a shutdown that owes nothing."""
        if self._started:
            _exchange_hint(self._handle, self.record, "")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if _HELD.get(str(self.path)) is self:
                del _HELD[str(self.path)]
            try:
                self._handle.close()
            except OSError:
                pass

    def __enter__(self) -> ResidentLock:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def _exchange_hint(handle: BinaryIO, record: Path, hint: str | None) -> bool | None:
    """Read the previous exit state and replace the record if supplied.

    Cleared is a record of exactly the offset byte; a new record is empty,
    and a process that did not end cleanly leaves its pid. The record lands
    as one whole file (:func:`_replace_record`), so a process killed while
    writing it leaves the previous verdict, never a blank one — except at
    a session start, which first empties the old verdict
    (:func:`_empty_record`): a running session is never left recorded as
    clean. The lock file is never replaced — the OS lock stays on it — so
    the pid rewritten in place there is only the refusal message's hint,
    written after the record.
    """
    try:
        previous = _read_record(record, handle)
        if hint is not None:
            data = bytes(_PID_OFFSET) + hint.encode("ascii")
            if hint:
                _empty_record(handle, record)
            _replace_record(record, data)
            handle.seek(0)
            handle.truncate(0)
            handle.seek(0)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        logger.warning("radio exit record unavailable (%s)", exc)
        return None
    if previous == b"\0":
        return True
    if previous.startswith(b"\0") and previous[1:].isdigit() and len(previous) < 32:
        return False
    if previous:
        logger.warning("invalid radio exit record; ignoring its previous state")
    return None


_HELD: dict[str, ResidentLock] = {}


def acquire_resident_lock(
    identity: str, *, cache_dir: str | Path | None = None
) -> ResidentLock | None:
    """Take the exclusive non-blocking lock for *identity*.

    Returns the held lock, or ``None`` (after logging one warning) when the
    lock directory or file cannot be created — the guard is a safety net,
    not a gate on a working setup. Raises ResidentAlreadyRunningError when
    another process holds the lock.

    The guard is per process: if this process already holds the lock for the
    same lock file, the held lock is returned instead of opening a second
    file description (which the OS would refuse). Acquired locks are kept in
    a module-level registry for the process lifetime; the OS still releases
    the underlying lock on exit, including SIGKILL.
    """
    path = lock_file_for_identity(identity, cache_dir=cache_dir)
    held = _HELD.get(str(path))
    if held is not None and not held.closed:
        held._previous_exit_clean = _exchange_hint(
            held._handle, held.record, str(held.pid)
        )
        return held
    try:
        handle = _open_locked_file(path)
    except OSError as exc:
        logger.warning(
            "single-instance guard unavailable (%s); starting without it", exc
        )
        return None
    lock = ResidentLock(identity, path, handle)
    _HELD[str(path)] = lock
    return lock


def open_rigctld_exit_record(
    config: RigctldBackendConfig,
    *,
    cache_dir: str | Path | None = None,
    defer_start: bool = False,
) -> ResidentLock | None:
    """Begin recording a managed session on an external rigctld endpoint.

    A concurrent client can use the radio immediately. It skips the record
    so it neither mistakes a live holder for a crash nor overwrites its hint.
    With ``defer_start`` the old hint stays until ``mark_session_started``.
    """
    host, separator, zone = config.host.strip().partition("%")
    identity = f"rigctld:{host.lower()}{separator}{zone}:{config.port}"
    try:
        path = lock_file_for_identity(identity, cache_dir=cache_dir)
        handle = _open_locked_file(path)
    except ResidentAlreadyRunningError:
        logger.info("rigctld exit record in use; starting without it")
        return None
    except OSError as exc:
        logger.warning("rigctld exit record unavailable (%s); starting without it", exc)
        return None
    return ResidentLock(identity, path, handle, defer_start=defer_start)


def _open_locked_file(path: Path) -> BinaryIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Open without truncation: a concurrent starter must leave the hint alone
    # before taking the fixed lock byte, which can be locked past EOF.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o666)
    try:
        handle: BinaryIO = os.fdopen(fd, "r+b")
    except OSError:
        os.close(fd)
        raise
    try:
        _lock_nonblocking(handle, path)
    except (ResidentAlreadyRunningError, OSError):
        try:
            handle.close()
        except OSError:
            pass
        raise
    return handle


def _lock_nonblocking(handle: BinaryIO, path: Path) -> None:
    # The lock-file path is passed explicitly: a handle opened with
    # os.fdopen reports an integer fd as its name, not the path, so the
    # holder pid is read from the known path instead.
    if sys.platform == "win32":
        # Lock one byte at a FIXED offset: every process guards the same
        # byte however long the pid hint after it grows.
        handle.seek(_LOCK_BYTE_OFFSET)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise ResidentAlreadyRunningError(_read_holder_pid(path)) from exc
            raise
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise ResidentAlreadyRunningError(_read_holder_pid(path)) from exc
        raise
