"""MOR-3391: one resident process per radio per computer — guard unit rows.

The guard lives in ``rigplane.cli._instance_guard``: resident commands take an
exclusive non-blocking OS file lock on a per-radio lock file before the radio
is opened. The OS lock is the authority; a pid written into the file is only
a hint for the refusal message.
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import sys
import threading
from io import BytesIO
from pathlib import Path

import pytest

from rigplane.backends.config import (
    LanBackendConfig,
    RigctldBackendConfig,
    SerialBackendConfig,
)
from rigplane.cli._instance_guard import (
    ResidentAlreadyRunningError,
    ResidentLock,
    _exchange_hint,
    _read_holder_pid,
    acquire_resident_lock,
    guards_backend,
    lock_file_for_identity,
    open_rigctld_exit_record,
    radio_lock_identity,
)

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")

_CHILD_HOLDER = (
    "import sys, time\n"
    "from rigplane.cli._instance_guard import acquire_resident_lock\n"
    "guard = acquire_resident_lock(sys.argv[1], cache_dir=sys.argv[2])\n"
    "print('READY', flush=True)\n"
    "time.sleep(60)\n"
)


def _spawn_holder(identity: str, cache_dir: Path) -> subprocess.Popen[str]:
    """Start a child that holds the guard for *identity* until killed."""
    env = dict(os.environ)
    src_path = SRC_DIR + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_path
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_HOLDER, identity, str(cache_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line.strip() == "READY", (
        f"holder child failed: {proc.stderr.read() if proc.stderr else ''}"
    )
    return proc


def _try_acquire(
    identity: str, cache_dir: Path, timeout_s: float = 10.0
) -> tuple[str, ResidentAlreadyRunningError | ResidentLock | None]:
    """Acquire in a worker thread with a bounded wait.

    The lock is non-blocking, so this always returns quickly. The bound
    exists so a regression to blocking mode fails instead of hanging the run.
    """
    results: queue.Queue[
        tuple[str, ResidentAlreadyRunningError | ResidentLock | None]
    ] = queue.Queue()

    def _worker() -> None:
        try:
            guard = acquire_resident_lock(identity, cache_dir=cache_dir)
        except ResidentAlreadyRunningError as exc:
            results.put(("refused", exc))
        else:
            results.put(("acquired", guard))

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        pytest.fail(
            "guard acquire hung past its bounded wait — the lock must be non-blocking"
        )
    return results.get_nowait()


@pytest.fixture()
def holder(tmp_path: Path):
    """A child process holding the guard for a LAN identity; killed on teardown."""
    identity = "lan:1.2.3.4:50001"
    proc = _spawn_holder(identity, tmp_path)
    yield proc, identity, tmp_path
    proc.kill()
    proc.wait(timeout=30)


def test_same_identity_refused_names_holder_pid(
    holder: tuple[subprocess.Popen[str], str, Path],
) -> None:
    """A second guard for the same radio is refused and names the holder's pid."""
    proc, identity, cache_dir = holder
    kind, result = _try_acquire(identity, cache_dir)
    assert kind == "refused"
    assert isinstance(result, ResidentAlreadyRunningError)
    assert str(proc.pid) in str(result)


def test_different_identity_not_blocked(
    holder: tuple[subprocess.Popen[str], str, Path],
) -> None:
    """A guard for another radio identity is unaffected by the held lock."""
    _, _, cache_dir = holder
    kind, result = _try_acquire("lan:1.2.3.9:50001", cache_dir)
    assert kind == "acquired"
    assert isinstance(result, ResidentLock)
    result.close()


def test_sigkill_releases_lock(tmp_path: Path) -> None:
    """After the holder dies by SIGKILL the same identity can be acquired."""
    identity = "lan:1.2.3.4:50001"
    proc = _spawn_holder(identity, tmp_path)
    proc.kill()  # SIGKILL: the OS releases the lock; no cleanup runs.
    proc.wait(timeout=30)
    kind, result = _try_acquire(identity, tmp_path)
    assert kind == "acquired"
    assert isinstance(result, ResidentLock)
    result.close()


def test_unwritable_cache_dir_warns_without_guard(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unusable cache dir logs one warning and starts without the guard."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    try:
        is_root = os.geteuid() == 0
    except AttributeError:  # Windows has no geteuid; chmod still applies.
        is_root = False
    if is_root or sys.platform == "win32":
        # Root bypasses permission bits, and Windows ignores directory
        # read-only attributes, so a regular file stands in for the
        # unwritable directory: creating locks/ under it fails either way.
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        cache_dir = blocker
    else:
        os.chmod(cache_dir, 0o500)
    try:
        with caplog.at_level(logging.WARNING, logger="rigplane.cli._instance_guard"):
            guard = acquire_resident_lock("lan:1.2.3.4:50001", cache_dir=cache_dir)
    finally:
        if cache_dir.is_dir():
            os.chmod(cache_dir, 0o700)
    assert guard is None
    assert any(
        "without" in rec.message.lower() and "guard" in rec.message.lower()
        for rec in caplog.records
    ), f"expected a no-guard warning, got {[r.message for r in caplog.records]}"


def test_same_process_reacquire_returns_held_lock(tmp_path: Path) -> None:
    """Re-entering in the same process reuses the held lock (per-process guard)."""
    identity = "lan:1.2.3.4:50001"
    first = acquire_resident_lock(identity, cache_dir=tmp_path)
    assert isinstance(first, ResidentLock)
    try:
        second = acquire_resident_lock(identity, cache_dir=tmp_path)
        assert second is first
    finally:
        first.close()
    third = acquire_resident_lock(identity, cache_dir=tmp_path)
    assert isinstance(third, ResidentLock)
    assert third is not first
    third.close()


def test_radio_lock_identity_rows() -> None:
    """The lock identity keys on the radio endpoint, not on credentials."""
    lan = LanBackendConfig(host="1.2.3.4", port=50001, username="a", password="b")
    same_radio = LanBackendConfig(
        host=" 1.2.3.4 ", port=50001, username="c", password="d"
    )
    other_radio = LanBackendConfig(host="1.2.3.9", port=50001)
    serial = SerialBackendConfig(device="/dev/ttyUSB0")
    assert radio_lock_identity(lan) == radio_lock_identity(same_radio)
    assert radio_lock_identity(lan) != radio_lock_identity(other_radio)
    assert radio_lock_identity(lan) != radio_lock_identity(serial)


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows-only: exercises the msvcrt.locking branch",
)
def test_windows_branch_cross_process_refused(tmp_path: Path) -> None:
    """On Windows a child-held lock refuses the parent and names the child pid.

    Same-process double acquire can never raise (the per-process registry
    short-circuits it), so the Windows byte-lock branch needs a child holder,
    like the POSIX row above.
    """
    identity = "lan:1.2.3.4:50001"
    proc = _spawn_holder(identity, tmp_path)
    try:
        kind, result = _try_acquire(identity, tmp_path)
    finally:
        proc.kill()
        proc.wait(timeout=30)
    assert kind == "refused"
    assert isinstance(result, ResidentAlreadyRunningError)
    assert str(proc.pid) in str(result)


def test_rigctld_backend_is_not_guarded() -> None:
    """The rigctld backend takes no resident lock.

    An external rigctld accepts several clients, so there is no exclusive
    radio session to protect — only LAN and local-serial backends are
    guarded.
    """
    rigctld = RigctldBackendConfig(host="1.2.3.4", port=4532)
    with pytest.raises(TypeError):
        radio_lock_identity(rigctld)
    assert guards_backend(rigctld) is False
    assert guards_backend(LanBackendConfig(host="1.2.3.4", port=50001)) is True
    assert guards_backend(SerialBackendConfig(device="/dev/ttyUSB0")) is True


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises os.path.realpath device symlinks",
)
def test_serial_symlink_maps_to_same_lock(tmp_path: Path) -> None:
    """A by-id symlink and its target digest to the same lock identity."""
    target = tmp_path / "ttyUSB0"
    target.write_text("")
    link_dir = tmp_path / "by-id"
    link_dir.mkdir()
    link = link_dir / "usb-serial-foo"
    os.symlink(target, link)
    assert radio_lock_identity(SerialBackendConfig(device=str(link))) == (
        radio_lock_identity(SerialBackendConfig(device=str(target)))
    )


def test_only_a_cleared_hint_reports_a_clean_previous_exit(tmp_path: Path) -> None:
    """MOR-6200: no file and a left pid are both "not known to be clean"."""
    identity = "lan:192.0.2.1:50001"

    def take() -> ResidentLock:
        lock = acquire_resident_lock(identity, cache_dir=tmp_path)
        assert lock is not None
        return lock

    first = take()
    assert not first.previous_exit_clean  # first start of this version
    first.close()

    second = take()
    assert not second.previous_exit_clean  # the first left its pid
    second.mark_clean_exit()
    second.close()

    third = take()
    assert third.previous_exit_clean
    assert _read_holder_pid(third.path) == os.getpid()
    third.close()

    assert not take().previous_exit_clean  # the third never said it was clean
    held = take()
    held.mark_clean_exit()
    assert take() is held and held.previous_exit_clean
    held.close()


def test_a_clean_exit_belongs_to_its_own_radio(tmp_path: Path) -> None:
    one = acquire_resident_lock("lan:192.0.2.1:50001", cache_dir=tmp_path)
    two = acquire_resident_lock("lan:192.0.2.2:50001", cache_dir=tmp_path)
    assert one is not None and two is not None
    one.mark_clean_exit()
    one.close()
    two.close()
    one = acquire_resident_lock("lan:192.0.2.1:50001", cache_dir=tmp_path)
    two = acquire_resident_lock("lan:192.0.2.2:50001", cache_dir=tmp_path)
    assert one is not None and two is not None
    assert one.previous_exit_clean and not two.previous_exit_clean
    one.close()
    two.close()


def test_failed_pid_write_does_not_leave_a_clean_exit_hint(tmp_path: Path) -> None:
    class FailingWrite(BytesIO):
        def write(self, _data: bytes, /) -> int:
            raise OSError("hint write failed")

    record = tmp_path / "locks" / "abc.exit"
    record.parent.mkdir(parents=True)
    record.write_bytes(b"\0")  # the previous verdict: clean
    with FailingWrite(b"\0") as handle:
        assert _exchange_hint(handle, record, "123") is None
        assert handle.getvalue() == b""
    # The record itself was landed first: the failed hint write cannot
    # leave the earlier clean verdict behind. It holds the new pid hint:
    # the offset byte, then the pid. (Written as two literals: b"\0123"
    # would parse the octal escape \012 and compare against b"\n3".)
    assert record.read_bytes() == b"\0" + b"123"


def _killed_before_landing(_source: object, _destination: object) -> None:
    raise OSError("killed before the record landed")


def test_a_verdict_that_did_not_land_keeps_the_previous_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-6495 review: a write killed mid-way cannot blank the record.

    The record used to be truncated before the new verdict was written, so a
    SIGKILL between the two left it empty: the next start then read "no
    verdict" and forgot the crash it should have recovered from. The verdict
    now lands as one whole file. Here the process dies right before that
    landing, while recording a clean exit: the clean verdict is not recorded
    — the safe side — and the crash evidence stays.
    """
    endpoint = RigctldBackendConfig(host="example.test")

    def take() -> ResidentLock:
        lock = open_rigctld_exit_record(endpoint, cache_dir=tmp_path)
        assert lock is not None
        return lock

    crashed = take()
    crashed.close()  # nothing marked its exit clean: its pid stays

    second = take()
    assert second.previous_exit_unclean  # the crash evidence
    with caplog.at_level(logging.WARNING, logger="rigplane.cli._instance_guard"):
        with monkeypatch.context() as dying:
            dying.setattr(os, "replace", _killed_before_landing)
            second.mark_clean_exit()
    second.close()
    assert "radio exit record unavailable" in caplog.text

    third = take()
    assert third.previous_exit_unclean and not third.previous_exit_clean
    third.close()


def test_an_upgrade_reads_the_verdict_left_in_the_lock_file(tmp_path: Path) -> None:
    """MOR-6495 review: the verdict moved to its own record; an installed
    version wrote it into the lock file.

    Before the record existed the verdict was the lock file's own content:
    a cleared hint is exactly the offset byte, and a holder that did not
    end cleanly leaves its pid after it. The first start after the upgrade
    finds no record and must read that, as before the move — or a clean
    shutdown turns into a recovery, a PTT-off under an operator's own
    transmission.
    """
    identity = "lan:192.0.2.1:50001"
    legacy = lock_file_for_identity(identity, cache_dir=tmp_path)
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"\0")
    upgraded = acquire_resident_lock(identity, cache_dir=tmp_path)
    assert upgraded is not None
    assert upgraded.previous_exit_clean and not upgraded.previous_exit_unclean
    upgraded.close()

    crashed_identity = "lan:192.0.2.2:50001"
    lock_file_for_identity(crashed_identity, cache_dir=tmp_path).write_bytes(
        b"\0" + b"765"
    )
    after_crash = acquire_resident_lock(crashed_identity, cache_dir=tmp_path)
    assert after_crash is not None
    assert after_crash.previous_exit_unclean and not after_crash.previous_exit_clean
    after_crash.close()


def test_a_session_that_cannot_record_its_start_is_not_a_clean_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-6495 review: the old clean verdict does not outlive a session start.

    The previous holder ended cleanly. Recording the next session's start
    fails (``os.replace``), the session runs anyway and is killed while
    keyed. The clean verdict it could not replace must not survive it: the
    next start finds no verdict and recovers, instead of trusting a clean
    exit that never happened.
    """
    endpoint = RigctldBackendConfig(host="example.test")

    def take() -> ResidentLock:
        lock = open_rigctld_exit_record(endpoint, cache_dir=tmp_path)
        assert lock is not None
        return lock

    clean = take()
    clean.mark_clean_exit()
    clean.close()

    keyed = open_rigctld_exit_record(endpoint, cache_dir=tmp_path, defer_start=True)
    assert keyed is not None
    assert keyed.previous_exit_clean
    with caplog.at_level(logging.WARNING, logger="rigplane.cli._instance_guard"):
        with monkeypatch.context() as failing:
            failing.setattr(os, "replace", _killed_before_landing)
            keyed.mark_session_started()
    assert "radio exit record unavailable" in caplog.text
    keyed.close()  # killed while keyed: nothing marks its exit clean

    after = take()
    assert not after.previous_exit_clean and not after.previous_exit_unclean
    after.close()


def test_rigctld_exit_record_is_optional_and_endpoint_scoped(
    tmp_path: Path,
) -> None:
    endpoint = RigctldBackendConfig(host="Example.test", port=4532)
    same_endpoint = RigctldBackendConfig(host="example.test", port=4532)
    other_endpoint = RigctldBackendConfig(host="example.test", port=4533)

    first = open_rigctld_exit_record(endpoint, cache_dir=tmp_path)
    assert first is not None
    with first:
        assert not first.previous_exit_clean and not first.previous_exit_unclean
        assert open_rigctld_exit_record(same_endpoint, cache_dir=tmp_path) is None
        other = open_rigctld_exit_record(other_endpoint, cache_dir=tmp_path)
        assert other is not None
        with other:
            assert not other.previous_exit_unclean

    second = open_rigctld_exit_record(same_endpoint, cache_dir=tmp_path)
    assert second is not None
    with second:
        assert second.previous_exit_unclean
        second.mark_clean_exit()

    third = open_rigctld_exit_record(endpoint, cache_dir=tmp_path)
    assert third is not None
    with third:
        assert third.previous_exit_clean and not third.previous_exit_unclean


def test_rigctld_unavailable_exit_record_warns_without_refusing_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "locks").touch()
    endpoint = RigctldBackendConfig(host="example.test")
    assert open_rigctld_exit_record(endpoint, cache_dir=tmp_path) is None
    assert "rigctld exit record unavailable" in caplog.text
