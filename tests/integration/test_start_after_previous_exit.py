"""MOR-6200: a start answers only for a key the previous process may have left.

Real ``rigplane web`` child processes, one after another, over one LAN radio
simulator in this process that keeps transmitting when a session ends. The only
thing the children share is the per-radio lock file of the instance guard.

A reconnect inside one process is ``tests/test_managed_tx_releases_only_ours``.

FAKE RADIO ONLY: the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import unittest.mock
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from rigplane.backends.config import LanBackendConfig  # noqa: E402
from rigplane.cli._instance_guard import (  # noqa: E402
    _PID_OFFSET,
    lock_file_for_identity,
    radio_lock_identity,
)
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane_testkit.icom import MockIcomRadio  # noqa: E402
from test_tx_under_fault_matrix import _http_json  # noqa: E402

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="real child processes, real UDP simulator"),
    pytest.mark.timeout(240),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

_START_BUDGET_S = 90.0
_EXIT_BUDGET_S = 45.0
_PTT_OFF = b"\x00\x00"


class _Station:
    """Starts ``rigplane web`` children that share one home directory."""

    def __init__(self, sim: MockIcomRadio, home: Path) -> None:
        self.sim = sim
        self.home = home
        self.port = 0
        self.child: asyncio.subprocess.Process | None = None

    def _env(self) -> dict[str, str]:
        return {
            **os.environ,
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
        }

    def _lock_file(self) -> Path:
        """The per-radio lock file the children find (cli/_instance_guard.py).

        Resolved the way the child resolves it: the cache directory the
        child's environment gives platformdirs, and the product's own
        identity and path functions.
        """
        import platformdirs

        with unittest.mock.patch.dict(os.environ, self._env(), clear=True):
            cache_dir = Path(platformdirs.user_cache_path("rigplane"))
        identity = radio_lock_identity(
            LanBackendConfig(host="127.0.0.1", port=self.sim.control_port)
        )
        return lock_file_for_identity(identity, cache_dir=cache_dir)

    def record_clean_exit(self) -> None:
        """Leave what a clean exit leaves: the lock file of exactly the
        locked byte (``_exchange_hint`` reads a cleared pid hint there).

        MOR-5212: a child answers the "did the last run leave a key"
        question itself only while its start is unsettled, and settles it
        on one PTT read bounded by ``TX_READ_DEADLINE_SECONDS`` (0.3 s). On
        a loaded host that read timed out, the run stayed unsettled, its
        clean quit wrote no record (``mark_clean_exit`` requires a settled
        start), and the next child released the keyed radio — by design
        (MOR-6200: a run that never learned cannot vouch). This row is
        about what follows a clean exit, so it starts from that record,
        as every later child in the row does after a settled run.
        """
        path = self._lock_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x00")

    async def start(self) -> None:
        env = self._env()
        log_path = self.home / "child.log"
        seen = log_path.stat().st_size if log_path.exists() else 0
        with open(log_path, "ab") as log:
            self.child = await asyncio.create_subprocess_exec(
                *(sys.executable, "-m", "rigplane", "--host", "127.0.0.1"),
                *("--control-port", str(self.sim.control_port)),
                *("--user", "testuser", "--pass", "testpass", "--model", "IC-7610"),
                *("web", "--listen", "127.0.0.1", "--port", "0"),
                *("--no-rigctld", "--no-discovery"),
                # INFO names a start that never settled in child.log
                # ("managed_tx.startup_unkey: ... leaving the rig untouched").
                *("--log-level", "INFO"),
                stdout=log,
                stderr=log,
                env=env,
            )
        end = asyncio.get_running_loop().time() + _START_BUDGET_S
        # The child binds port 0 and logs the port it got: a port probed here first
        # could be taken by the time the child binds it.
        self.port = 0
        while True:
            self.port = self.port or self._logged_port(seen)
            # The provider is published after the start decided about a keyed radio.
            if self.port and await self._managed_tx_available():
                break
            assert self.child.returncode is None, self.log()
            assert asyncio.get_running_loop().time() < end, self.log()
            await asyncio.sleep(0.1)

    def _logged_port(self, seen: int) -> int:
        new = (self.home / "child.log").read_bytes()[seen:]
        found = re.search(rb"web server listening on http://127\.0\.0\.1:(\d+)", new)
        return int(found.group(1)) if found else 0

    async def _managed_tx_available(self) -> bool:
        try:
            status, body = await _http_json(
                self.port, "GET", "/api/v1/managed-transmit"
            )
        except (OSError, asyncio.IncompleteReadError, TimeoutError):
            return False
        return status == 200 and body["managedTransmit"]["status"] == "available"

    async def key(self) -> None:
        status, body = await _http_json(
            self.port,
            "POST",
            "/api/v1/managed-transmit/command",
            {"operation": "transmit_on"},
        )
        assert status == 202, body
        await await_until(lambda: self.sim.ptt_on, timeout=10)

    async def quit(self) -> None:
        assert self.child is not None
        self.child.terminate()
        await asyncio.wait_for(self.child.wait(), _EXIT_BUDGET_S)

    async def kill(self) -> None:
        assert self.child is not None
        self.child.kill()
        await self.child.wait()

    def offs(self) -> int:
        return sum(1 for _, on in self.sim.ptt_set_writes if not on)

    def assert_recorded_a_clean_exit(self) -> None:
        """The precondition of leaving a key alone: the run that quit recorded it.

        A run that never got a PTT readback, or that did not finish its shutdown,
        records nothing, and the next start then releases a keyed radio by design.
        """
        records = list(self.home.rglob("locks/*.lock"))
        assert len(records) == 1, f"lock records: {records}\n{self.log()}"
        assert records[0].stat().st_size == _PID_OFFSET, (
            "the run that just quit did not record a clean exit (no PTT readback, "
            f"or an unfinished shutdown)\n{self.log()}"
        )

    def log(self) -> str:
        """The whole log: the line that explains a failure can be far from the end."""
        return (self.home / "child.log").read_text(errors="replace")


@pytest.fixture
async def station(tmp_path: Path) -> AsyncIterator[_Station]:
    # A real radio's LAN audio port answers, and it keeps sending CI-V while the
    # server boots. Without the first, a host with a loopback audio device spends
    # ten seconds on RX discovery; without the second, any boot longer than the
    # CI-V idle window fails the readiness gate (MOR-6637).
    sim = MockIcomRadio(
        stateful_ptt=True,
        ptt_on_session_loss="hold",
        enable_audio=True,
        unsolicited_civ=True,
    )
    await sim.start()
    built = _Station(sim, tmp_path)
    try:
        yield built
    finally:
        if built.child is not None and built.child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                built.child.kill()
            await built.child.wait()
        await sim.stop()


async def test_after_a_clean_exit_a_keyed_radio_is_left_alone(
    station: _Station,
) -> None:
    # The row starts after a clean exit: the record one leaves is there
    # before the first child (MOR-5212, see _Station.record_clean_exit).
    station.record_clean_exit()
    await station.start()
    await station.quit()
    station.assert_recorded_a_clean_exit()
    station.sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
    before = station.offs()
    await station.start()
    assert station.offs() == before, station.log()
    assert station.sim.ptt_on
    # Nor does the quit cut it, and that quit is clean again.
    await station.quit()
    station.assert_recorded_a_clean_exit()
    await station.start()
    assert station.offs() == before, station.log()
    assert station.sim.ptt_on


async def test_after_a_kill_the_key_it_left_is_released(station: _Station) -> None:
    await station.start()
    await station.quit()  # a clean record from before must not survive
    await station.start()
    await station.key()
    await station.kill()
    assert station.sim.ptt_on
    await station.start()
    await await_until(lambda: not station.sim.ptt_on, timeout=15)


async def test_after_an_unconfirmed_release_at_quit_it_is_released(
    station: _Station, monkeypatch: pytest.MonkeyPatch
) -> None:
    sim = station.sim
    await station.start()
    await station.key()
    dispatch = sim._dispatch_civ  # noqa: SLF001

    def deaf_to_ptt_off(cmd: int, payload: bytes, sender: int) -> bytes | None:
        if cmd == 0x1C and payload == _PTT_OFF:
            return None
        return dispatch(cmd, payload, sender)

    with monkeypatch.context() as lost:
        lost.setattr(sim, "_dispatch_civ", deaf_to_ptt_off)
        await station.quit()
    assert sim.ptt_on
    await station.start()
    await await_until(lambda: not sim.ptt_on, timeout=15)


async def test_the_first_start_ever_releases_a_keyed_radio(station: _Station) -> None:
    station.sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
    await station.start()
    await await_until(lambda: not station.sim.ptt_on, timeout=15)
    assert station.offs()
