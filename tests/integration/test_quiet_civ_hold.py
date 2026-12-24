"""``rigplane ptt --for`` keys a G7250 and then stays silent until it unkeys.

MOR-6459. A bench row measures how long the radio stays keyed when no command
reaches it, so nothing of ours may restart the radio's own timer. The one-shot
``ptt`` command has no web server, no poller and no rigctld seat. These cases
run the real command against the simulators, over LAN and over USB serial:

* after the key settles, no CI-V frame reaches the radio until the release;
* no OpenClose nudge happens in between;
* Ctrl-C in the middle releases the radio at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import warnings
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(
        reason="the CI-V watchdog runs on the real clock through a 14 s hold"
    ),
]

import test_tx_under_fault_matrix as matrix  # noqa: E402
from rigplane import cli  # noqa: E402
from rigplane.commands import parse_civ_frame  # noqa: E402
from rigplane.profiles import get_radio_profile  # noqa: E402
from rigplane.testing.timing import await_until  # noqa: E402
from testkit.test_g7250_session_wire import (  # noqa: E402
    _DEVICE,
    _G7250BenchFake,
    _mount,
)

_MODEL = "G7250"
_HOLD_S = 14.0
_SETTLE_S = 2.0  # a read-back of the key may still leave
_RADIO_TIMER_S = 10.0  # the maker's CI-V Reference Rev 1.2, p. 9
_RELEASE_AT_S = 5.0
_RELEASE_BUDGET_S = 1.0
_Triple = tuple[int, int | None, bytes]
_KEY: _Triple = (0x1C, 0x00, b"\x01")
_UNKEY: _Triple = (0x1C, 0x00, b"\x00")


@dataclass
class _Rig:
    argv: list[str]
    ptt: Callable[[], bool]
    wire: Callable[[], list[_Triple]]
    nudges: list[float] = field(default_factory=list)


@contextlib.asynccontextmanager
async def _lan(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Rig]:
    sim = matrix.MockIcomRadio(
        single_owner=True,
        stateful_ptt=True,
        ptt_on_session_loss="hold",
        unsolicited_civ=False,
        radio_addr=get_radio_profile(_MODEL).civ_addr,
        write_confirmation="echo",
        capture_civ_frames=True,
    )
    await sim.start()
    monkeypatch.setenv("ICOM_PASS", "testpass")
    try:
        yield _Rig(
            [
                *("--model", _MODEL, "--backend", "lan", "--host", "127.0.0.1"),
                *("--control-port", str(sim.control_port), "--user", "testuser"),
            ],
            lambda: sim.ptt_on,
            lambda: [
                (f.command, f.sub, f.data)
                for f in map(parse_civ_frame, sim.civ_frames_received)
            ],
        )
    finally:
        await sim.stop()


@contextlib.asynccontextmanager
async def _usb(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Rig]:
    fake = _G7250BenchFake()
    _mount(monkeypatch, fake, [])
    yield _Rig(
        ["--model", _MODEL, "--serial-port", _DEVICE],
        lambda: fake.ptt,
        lambda: [(f.command, f.sub, f.data) for f in fake.commands],
    )


_LINKS = {"lan": _lan, "usb": _usb}


@dataclass
class _Run:
    """One ``ptt`` command and every frame it sent, stamped from the key."""

    task: asyncio.Task[int]
    keyed_at: float
    frames: list[tuple[float, _Triple]]


@contextlib.asynccontextmanager
async def _keyed(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Run]:
    loop = asyncio.get_running_loop()
    create_radio = cli.create_radio

    def create(config: Any) -> Any:
        radio: Any = create_radio(config)
        radio._enumerate_serial_ports_fn = lambda: []
        send = radio._send_open_close

        async def counted(*args: Any, **kwargs: Any) -> Any:
            if rig.ptt():
                rig.nudges.append(loop.time())
            return await send(*args, **kwargs)

        radio._send_open_close = counted
        return radio

    monkeypatch.setattr(cli, "create_radio", create)
    parser = cli._build_parser()
    args = parser.parse_args([*rig.argv, "ptt", "--for", str(_HOLD_S)])
    cli._finalize_ptt_args(parser, args)
    frames: list[tuple[float, _Triple]] = []

    async def watch() -> None:
        while True:
            wire = rig.wire()
            frames.extend((loop.time(), frame) for frame in wire[len(frames) :])
            await asyncio.sleep(0.005)

    watcher = asyncio.create_task(watch())
    task = asyncio.create_task(cli._run(args))
    try:
        await await_until(
            lambda: rig.ptt() or task.done(),
            timeout=40.0,
            description="the radio is keyed",
        )
        assert not task.done(), task.result()
        yield _Run(task, loop.time(), frames)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def _since_key(run: _Run) -> list[tuple[float, _Triple]]:
    key = next(i for i, (_, frame) in enumerate(run.frames) if frame == _KEY)
    return [(round(at - run.keyed_at, 2), frame) for at, frame in run.frames[key:]]


@pytest.mark.parametrize("link", _LINKS)
async def test_the_ptt_command_is_silent_while_it_holds(
    link: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _LINKS[link](monkeypatch) as rig:
        async with _keyed(rig, monkeypatch) as run:
            code = await asyncio.wait_for(run.task, _HOLD_S + 15.0)
            await asyncio.sleep(0.05)  # the watcher's last pass
        sent = _since_key(run)
        evidence = f"{link}: from the key {sent}, nudges {len(rig.nudges)}, exit {code}"
        warnings.warn(evidence, UserWarning, stacklevel=1)
        assert code == 0, evidence
        assert not rig.ptt(), evidence
        released = next(at for at, frame in sent if frame == _UNKEY)
        held = [(at, frame) for at, frame in sent if _SETTLE_S <= at < released]
        assert held == [], evidence
        assert released - _SETTLE_S > _RADIO_TIMER_S, evidence
        assert rig.nudges == [], evidence


@pytest.mark.parametrize("link", _LINKS)
async def test_ctrl_c_in_the_middle_releases_at_once(
    link: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _LINKS[link](monkeypatch) as rig:
        async with _keyed(rig, monkeypatch) as run:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(_RELEASE_AT_S)
            assert rig.ptt()
            assert not run.task.done()
            pressed = loop.time()
            os.kill(os.getpid(), signal.SIGINT)
            await await_until(
                lambda: not rig.ptt(), timeout=20.0, description="the radio is unkeyed"
            )
            elapsed = loop.time() - pressed
            code = await asyncio.wait_for(run.task, 15.0)
        warnings.warn(
            f"{link}: released {elapsed * 1000:.0f} ms after Ctrl-C, exit {code}",
            UserWarning,
            stacklevel=1,
        )
        assert elapsed < _RELEASE_BUDGET_S, elapsed
        assert code == 128 + signal.SIGINT
