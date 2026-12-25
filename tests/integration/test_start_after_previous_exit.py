"""MOR-6200 and MOR-6495: recover a key the previous process may have left.

Real ``rigplane web`` child processes, one after another, over a LAN radio
or external rigctld simulator that keeps transmitting when a session ends.

A reconnect inside one process is ``tests/test_managed_tx_releases_only_ours``.

FAKE RADIO ONLY: the simulator; nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Generic, TypeVar

import platformdirs
import pytest

# Make tests/integration/ importable.
sys.path.insert(0, str(Path(__file__).parent))

from fake_rigctld import FakeRigctldServer  # noqa: E402
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane_testkit.icom import MockIcomRadio  # noqa: E402
from test_tx_under_fault_matrix import _http_json  # noqa: E402

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="real child processes and loopback simulators"),
    pytest.mark.timeout(240),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

_START_BUDGET_S = 90.0
_EXIT_BUDGET_S = 45.0
_PTT_OFF = b"\x00\x00"
_Simulator = TypeVar("_Simulator", MockIcomRadio, FakeRigctldServer)


class _Station(Generic[_Simulator]):
    """Starts ``rigplane web`` children that share one home directory."""

    def __init__(
        self,
        sim: _Simulator,
        home: Path,
        radio_args: tuple[str, ...],
        ptt_on: Callable[[], bool],
        offs: Callable[[], int],
    ) -> None:
        self.sim = sim
        self.home = home
        self.radio_args = radio_args
        self.ptt_on = ptt_on
        self.offs = offs
        self.port = 0
        self.child: asyncio.subprocess.Process | None = None

    async def spawn(self) -> asyncio.subprocess.Process:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        env = {
            **os.environ,
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
        }
        with open(self.home / "child.log", "ab") as log:
            self.child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "rigplane",
                *self.radio_args,
                *("web", "--listen", "127.0.0.1", "--port", str(self.port)),
                *("--no-rigctld", "--no-discovery"),
                stdout=log,
                stderr=log,
                env=env,
            )
        return self.child

    async def start(self) -> None:
        child = await self.spawn()
        end = asyncio.get_running_loop().time() + _START_BUDGET_S
        # The provider is published after the start decided about a keyed radio.
        while not await self._managed_tx_available():
            assert child.returncode is None, self.log()
            assert asyncio.get_running_loop().time() < end, self.log()
            await asyncio.sleep(0.1)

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
        await await_until(self.ptt_on, timeout=10)

    async def quit(self) -> None:
        assert self.child is not None
        self.child.terminate()
        await asyncio.wait_for(self.child.wait(), _EXIT_BUDGET_S)

    async def kill(self) -> None:
        assert self.child is not None
        self.child.kill()
        await self.child.wait()

    async def cleanup(self) -> None:
        if self.child is not None and self.child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.child.kill()
            await self.child.wait()

    def log(self) -> str:
        return (self.home / "child.log").read_text(errors="replace")[-4000:]


@pytest.fixture
async def station(tmp_path: Path) -> AsyncIterator[_Station[MockIcomRadio]]:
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
    built = _Station(
        sim,
        tmp_path,
        (
            "--host",
            "127.0.0.1",
            "--control-port",
            str(sim.control_port),
            "--user",
            "testuser",
            "--pass",
            "testpass",
            "--model",
            "IC-7610",
        ),
        lambda: sim.ptt_on,
        lambda: sum(1 for _, on in sim.ptt_set_writes if not on),
    )
    try:
        yield built
    finally:
        await built.cleanup()
        await sim.stop()


async def test_after_a_clean_exit_a_keyed_radio_is_left_alone(
    station: _Station[MockIcomRadio],
) -> None:
    await station.start()
    await station.quit()
    station.sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
    before = station.offs()
    await station.start()
    assert station.offs() == before, station.log()
    assert station.sim.ptt_on
    # Nor does the quit cut it, and that quit is clean again.
    await station.quit()
    await station.start()
    assert station.offs() == before, station.log()
    assert station.sim.ptt_on


async def test_after_a_kill_the_key_it_left_is_released(
    station: _Station[MockIcomRadio],
) -> None:
    await station.start()
    await station.quit()  # a clean record from before must not survive
    await station.start()
    await station.key()
    await station.kill()
    assert station.sim.ptt_on
    await station.start()
    await await_until(lambda: not station.sim.ptt_on, timeout=15)


async def test_after_an_unconfirmed_release_at_quit_it_is_released(
    station: _Station[MockIcomRadio], monkeypatch: pytest.MonkeyPatch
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


async def test_the_first_start_ever_releases_a_keyed_radio(
    station: _Station[MockIcomRadio],
) -> None:
    station.sim._set_simulated_ptt(True, wire_set=False)  # noqa: SLF001
    await station.start()
    await await_until(lambda: not station.sim.ptt_on, timeout=15)
    assert station.offs()


@pytest.fixture
async def rigctld_station(tmp_path: Path) -> AsyncIterator[_Station[FakeRigctldServer]]:
    async with FakeRigctldServer() as sim:
        host, port = sim.address
        built = _Station(
            sim,
            tmp_path,
            ("--backend", "rigctld", "--host", host, "--control-port", str(port)),
            lambda: sim.state.ptt != 0,
            lambda: sim.commands_seen.count("T 0"),
        )
        try:
            yield built
        finally:
            await built.cleanup()


@pytest.mark.parametrize("previous_clean_exit", [False, True], ids=["first", "clean"])
async def test_rigctld_start_leaves_foreign_tx_on(
    rigctld_station: _Station[FakeRigctldServer], previous_clean_exit: bool
) -> None:
    station = rigctld_station
    if previous_clean_exit:
        await station.start()
        await station.key()
        await station.quit()
        assert not station.ptt_on(), station.log()
    station.sim.state.ptt = 1
    before = station.offs()
    first_command = len(station.sim.commands_seen)
    await station.start()
    assert "t" in station.sim.commands_seen[first_command:], station.log()
    assert station.ptt_on(), station.log()
    assert station.offs() == before, station.log()


async def test_rigctld_start_releases_tx_left_by_a_crash(
    rigctld_station: _Station[FakeRigctldServer],
) -> None:
    station = rigctld_station
    await station.start()
    await station.quit()  # The next run must replace this clean record.
    await station.start()
    await station.key()
    await station.kill()
    assert station.ptt_on()
    before = station.offs()
    await station.start()
    await await_until(lambda: not station.ptt_on(), timeout=15)
    assert station.offs() > before


@pytest.mark.parametrize("previous_exit", ["absent", "clean", "crash"])
@pytest.mark.parametrize("failure", ["config", "vfo_probe"])
async def test_rigctld_start_without_a_ptt_read_preserves_the_previous_verdict(
    rigctld_station: _Station[FakeRigctldServer],
    previous_exit: str,
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    station = rigctld_station
    if previous_exit != "absent":
        await station.start()
        if previous_exit == "crash":
            await station.key()
            await station.kill()
            assert station.ptt_on(), station.log()
        else:
            await station.quit()
    if previous_exit != "crash":
        station.sim.state.ptt = 1
    before = station.offs()
    first_command = len(station.sim.commands_seen)
    with contextlib.ExitStack() as cleanup:
        if failure == "config":
            with monkeypatch.context() as paths:
                paths.setenv("HOME", str(station.home))
                paths.setenv("XDG_CONFIG_HOME", str(station.home / "config"))
                config = platformdirs.user_config_path("rigplane") / "managed-tx.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text("{", encoding="utf-8")
            cleanup.callback(config.unlink)
        else:
            # Drop the startup connection at the VFO probe, before the PTT read.
            disconnects = station.sim.behavior.disconnect_commands
            disconnects.add("v")
            cleanup.callback(disconnects.remove, "v")
        child = await station.spawn()
        assert await asyncio.wait_for(child.wait(), _EXIT_BUDGET_S) == 1, station.log()

    commands = station.sim.commands_seen[first_command:]
    if failure == "config":
        assert "managed TX TOT config is invalid" in station.log()
        assert not commands, station.log()
    else:
        assert "v" in commands and "t" not in commands, station.log()
    assert station.offs() == before, station.log()

    await station.start()
    if previous_exit == "crash":
        await await_until(lambda: not station.ptt_on(), timeout=15)
        assert station.offs() > before, station.log()
    else:
        assert station.ptt_on(), station.log()
        assert station.offs() == before, station.log()


async def test_rigctld_disconnect_settles_the_unreadable_startup_ptt(
    rigctld_station: _Station[FakeRigctldServer],
) -> None:
    station = rigctld_station
    await station.start()
    await station.key()
    await station.kill()
    assert station.ptt_on(), station.log()
    before = station.offs()
    first_command = len(station.sim.commands_seen)

    station.sim.behavior.unsupported_commands.add("t")
    try:
        await station.start()
        assert "t" in station.sim.commands_seen[first_command:], station.log()
        assert station.offs() == before and station.ptt_on(), station.log()
        status, body = await _http_json(station.port, "POST", "/api/v1/radio/disconnect")
        assert status == 200 and body["status"] == "disconnected", body
        assert station.offs() > before and not station.ptt_on(), station.log()
        await station.quit()
    finally:
        station.sim.behavior.unsupported_commands.remove("t")

    station.sim.state.ptt = 1  # A foreign TX started after the clean quit.
    before = station.offs()
    await station.start()
    assert station.offs() == before and station.ptt_on(), station.log()


async def test_rigctld_start_releases_tx_left_by_an_unconfirmed_quit(
    rigctld_station: _Station[FakeRigctldServer],
) -> None:
    station = rigctld_station
    await station.start()
    await station.key()
    before = station.offs()
    station.sim.behavior.unsupported_commands.add("T 0")
    await station.quit()
    assert station.ptt_on(), station.log()
    assert station.offs() > before, station.log()
    station.sim.behavior.unsupported_commands.remove("T 0")
    before = station.offs()
    await station.start()
    await await_until(lambda: not station.ptt_on(), timeout=15)
    assert station.offs() > before
