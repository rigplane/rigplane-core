"""A raw CI-V transaction keeps our own server silent while the radio is keyed.

MOR-6459. A bench row measures how long a radio stays keyed when no command
reaches it. The server's own polls would restart the radio's timer, so the row
holds the CI-V stream with one raw transaction: an S-meter read that waits for
an ACK which never comes. These cases prove it against the simulators, through
the real web server, over LAN and over USB serial:

* no CI-V frame but that one read reaches the radio during the hold;
* no reconnect and no OpenClose nudge happens in it;
* a release sent in the middle reaches the radio at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import warnings
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(
        reason="the CI-V watchdog and the pollers run on the real clock for 14 s"
    ),
]

import test_tx_under_fault_matrix as matrix  # noqa: E402
from rigplane.backends.factory import create_radio  # noqa: E402
from rigplane.cli import _build_backend_config, _build_parser  # noqa: E402
from rigplane.commands import parse_civ_frame  # noqa: E402
from rigplane.profiles import get_radio_profile  # noqa: E402
from rigplane.radio import IcomRadio  # noqa: E402
from rigplane.runtime.managed_tx_composition import (  # noqa: E402
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane.web.server import WebConfig, WebServer  # noqa: E402
from rigplane.web.web_startup import (  # noqa: E402
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from testkit.test_g7250_session_wire import (  # noqa: E402
    _DEVICE,
    _G7250BenchFake,
    _mount,
)

_MODEL = "G7250"
_HOLD_S = 14.0
_CHECKED_S = 13.0  # inside the hold, longer than the radio's own 10 s
_RELEASE_AT_S = 5.0
_RELEASE_BUDGET_S = 1.0
_S_METER = (0x15, 0x02, b"")
_Triple = tuple[int, int | None, bytes]


@dataclass
class _Rig:
    port: int
    radio: Any
    ptt: Callable[[], bool]
    wire: Callable[[], list[_Triple]]
    nudges: list[float]


def _count_nudges(radio: Any, nudges: list[float]) -> None:
    send = getattr(radio, "_send_open_close", None)
    if send is None:
        return

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nudges.append(asyncio.get_running_loop().time())
        return await send(*args, **kwargs)

    radio._send_open_close = counted


@contextlib.asynccontextmanager
async def _lan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Rig]:
    def build(**kwargs: Any) -> IcomRadio:
        return IcomRadio(**{**kwargs, "model": _MODEL})

    monkeypatch.setattr(matrix, "IcomRadio", build)
    stack = await matrix._stand_up_stack(
        tmp_path,
        loss="hold",
        tot_seconds=60.0,
        unsolicited=False,
        sim_options={
            "radio_addr": get_radio_profile(_MODEL).civ_addr,
            "write_confirmation": "echo",
            "capture_civ_frames": True,
        },
    )
    nudges: list[float] = []
    _count_nudges(stack.radio, nudges)
    try:
        await matrix._wait_ptt_observed(stack.web, matrix._GATE_TIMEOUT_S)
        yield _Rig(
            stack.web.port,
            stack.radio,
            lambda: stack.sim.ptt_on,
            lambda: [
                (f.command, f.sub, f.data)
                for f in map(parse_civ_frame, stack.sim.civ_frames_received)
            ],
            nudges,
        )
    finally:
        await matrix._tear_down_stack(stack)


@contextlib.asynccontextmanager
async def _usb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Rig]:
    fake = _G7250BenchFake()
    _mount(monkeypatch, fake, [])
    args = _build_parser().parse_args(
        ["--model", _MODEL, "--serial-port", _DEVICE, "status"]
    )
    radio = create_radio(await _build_backend_config(args))
    radio._enumerate_serial_ports_fn = lambda: []
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await asyncio.wait_for(radio.connect(), 30)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    prepare_managed_tx_observation_generation(web)
    await composition.bind_state_store(web.command_state_store)
    attach_managed_tx_composition(web, composition)
    nudges: list[float] = []
    _count_nudges(radio, nudges)
    try:
        await asyncio.wait_for(web.start(), matrix._GATE_TIMEOUT_S)
        await matrix._wait_ptt_observed(web, matrix._GATE_TIMEOUT_S)
        yield _Rig(
            web.port,
            radio,
            lambda: fake.ptt,
            lambda: [(f.command, f.sub, f.data) for f in fake.commands],
            nudges,
        )
    finally:
        with contextlib.suppress(Exception):
            await web.stop()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(radio.disconnect(), 10.0)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                composition.shutdown(termination=asyncio.Event()), 5.0
            )


_LINKS = {"lan": _lan, "usb": _usb}


async def _hold(port: int) -> tuple[int, dict[str, Any]]:
    """The recipe: one S-meter read that waits for an ACK."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        body = json.dumps(
            {
                "command": 0x15,
                "sub": 0x02,
                "expect": "ack",
                "timeout_ms": _HOLD_S * 1000,
            }
        ).encode()
        writer.write(
            f"POST /api/v1/civ/transaction HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), _HOLD_S + 10.0)
        head, _, payload = raw.partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), json.loads(payload or b"{}")
    finally:
        writer.close()


async def _operate(port: int, operation: str) -> None:
    status, document = await matrix._http_json(
        port, "POST", "/api/v1/managed-transmit/command", {"operation": operation}
    )
    assert status == 202, (operation, status, document)


async def _key_and_hold(rig: _Rig) -> tuple[asyncio.Task[Any], int]:
    """Key, start the hold; return it with the wire index of its one read."""
    await _operate(rig.port, "transmit_on")
    await await_until(rig.ptt, timeout=10.0, description="the radio is keyed")
    # The server really polls when nothing holds the stream.
    polled = len(rig.wire())
    await await_until(
        lambda: len(rig.wire()) >= polled + 5, timeout=10.0, description="polls flow"
    )
    rig.nudges.clear()
    before = len(rig.wire())
    hold = asyncio.create_task(_hold(rig.port))
    # The poller reads the S meter too: the hold owns the stream once claimed.
    await await_until(
        lambda: rig.radio.external_cat_session_active and len(rig.wire()) > before,
        timeout=5.0,
        description="the hold owns the CI-V stream",
    )
    await asyncio.sleep(0.5)  # a read already queued may still leave
    return hold, before


@pytest.mark.parametrize("link", _LINKS)
async def test_the_hold_keeps_the_server_silent(
    link: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _LINKS[link](tmp_path, monkeypatch) as rig:
        hold, before = await _key_and_hold(rig)
        settled = len(rig.wire())
        epoch = rig.radio._civ_epoch
        await asyncio.sleep(_CHECKED_S - 0.5)
        frames = rig.wire()
        evidence = (
            f"{link}: at the start of the hold {frames[before:settled]}, "
            f"later {frames[settled:]}, nudges {len(rig.nudges)}, "
            f"hold done {hold.done()} {hold.result() if hold.done() else ''}"
        )
        warnings.warn(evidence, UserWarning, stacklevel=1)
        assert not hold.done(), evidence
        assert _S_METER in frames[before:settled], evidence
        assert frames[settled:] == [], evidence
        assert rig.nudges == [], evidence
        assert rig.radio._civ_epoch == epoch, evidence
        assert rig.ptt(), evidence

        status, document = await hold
        assert (status, document.get("error")) == (504, "transaction_timeout")
        # Polling returns by itself.
        await await_until(
            lambda: len(rig.wire()) > len(frames) + 5,
            timeout=10.0,
            description="polls return after the hold",
        )
        await _operate(rig.port, "force_off")
        await await_until(
            lambda: not rig.ptt(), timeout=5.0, description="the radio is unkeyed"
        )


@pytest.mark.parametrize("link", _LINKS)
async def test_a_release_during_the_hold_goes_out_at_once(
    link: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _LINKS[link](tmp_path, monkeypatch) as rig:
        loop = asyncio.get_running_loop()
        hold, _ = await _key_and_hold(rig)
        await asyncio.sleep(_RELEASE_AT_S - 0.5)
        assert not hold.done(), hold.result()
        assert rig.ptt()
        started = loop.time()
        release = asyncio.create_task(_operate(rig.port, "force_off"))
        await await_until(
            lambda: not rig.ptt(), timeout=20.0, description="the radio is unkeyed"
        )
        elapsed = loop.time() - started
        await release
        warnings.warn(
            f"{link}: released {elapsed * 1000:.0f} ms after the request, "
            f"hold done {hold.done()}",
            UserWarning,
            stacklevel=1,
        )
        assert elapsed < _RELEASE_BUDGET_S, elapsed
        hold.cancel()
        await asyncio.gather(hold, return_exceptions=True)
