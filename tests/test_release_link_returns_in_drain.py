"""MOR-6465: a link that returns inside the shutdown drain carries the release.

Keyed, the link to the radio is lost, the user quits, and the link comes back
2 s into the 3 s drain, between two of the backend's own reconnect tries. The
radio must not stay keyed. A transmission that is not ours is left alone, and
a link that never returns ends in a message and a release at the next start.

One row per backend over its simulator, with the production web server and its
poller running, as they do until the drain ends. A failure that starts with
``SETUP`` says the scenario was not reached and proves nothing.

FAKE RADIOS ONLY: nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fake_rigctld import FakeRigctldServer
from integration.test_tx_under_fault_matrix import _WsKeyClient
from rigplane import cli
from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.diagnostics.contributors.radio import RadioContributor
from rigplane.radio import IcomRadio
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.yaesu import FakeCatRadio
from test_yaesu_audio import FakeAudioDriver

pytestmark = [
    pytest.mark.timeout(150),
    pytest.mark.realtime(
        reason="the backends' own reconnect waits and the drain, on the clocks they read"
    ),
]

_WIDEN_LIMIT_S = 30.0
_UNCONFIRMED = "unkey unconfirmed; the radio may still be transmitting"


@dataclass
class _Rig:
    #: A new client of the same radio, as a process start makes one.
    new_radio: Callable[[], Any]
    keyed: Callable[[], bool]
    key_at_radio: Callable[[], None]
    #: PTT-off and key commands the radio received.
    offs: Callable[[], int]
    ons: Callable[[], int]
    drop: Callable[[], Awaitable[None]]
    restore: Callable[[], Awaitable[None]]
    close: Callable[[], Awaitable[None]]
    #: Stop once two tries are this far apart (the wait only grows), and this
    #: long after the second one, so the next own try misses the link.
    widened_s: float
    stop_after_try_s: float
    #: When the link returns, into the 3 s drain.
    link_back_s: float = 2.0
    #: Drive the shutdown drain on the virtual clock. Only the in-process
    #: serial fake qualifies: its answers are loop callbacks, never kernel
    #: I/O, so nothing real has to arrive while loop time is virtual.
    virtual_drain: bool = False
    #: Loop time and outcome of every try to open the link.
    opens: list[tuple[float, bool]] = field(default_factory=list)
    radio: Any = None
    composition: Any = None
    server: Any = None

    def record(self, open_link: Callable[..., Awaitable[Any]]) -> Any:
        async def recorded(*args: Any, **kwargs: Any) -> Any:
            started = asyncio.get_running_loop().time()
            try:
                result = await open_link(*args, **kwargs)
            except Exception:
                self.opens.append((started, False))
                raise
            self.opens.append((started, True))
            return result

        return recorded

    def widened(self) -> bool:
        failed = [at for at, ok in self.opens if not ok]
        if self.widened_s == 0:
            return bool(failed)
        return len(failed) > 1 and failed[-1] - failed[-2] >= self.widened_s

    async def lose_link(self) -> None:
        await self.drop()
        self.opens.clear()
        await await_until(
            lambda: any(not ok for _, ok in self.opens),
            timeout=60,
            description="SETUP: a failed try to reopen the link",
        )


async def _rigctld_rig() -> _Rig:
    daemons = [FakeRigctldServer()]
    await daemons[0].start()
    host, port, state = daemons[0].host, daemons[0].port, daemons[0].state

    def new_radio() -> RigctldClientRadio:
        radio = RigctldClientRadio(host=host, port=port)
        radio._transport.connect = rig.record(radio._transport.connect)
        return radio

    async def restore() -> None:
        daemons.append(FakeRigctldServer(host=host, port=port, state=state))
        await daemons[-1].start()

    async def close() -> None:
        await daemons[-1].stop()

    def seen(command: str) -> int:
        return sum(daemon.commands_seen.count(command) for daemon in daemons)

    rig = _Rig(
        new_radio,
        lambda: state.ptt == 1,
        lambda: setattr(state, "ptt", 1),
        lambda: seen("T 0"),
        lambda: seen("T 1"),
        daemons[0].stop,
        restore,
        close,
        # Its own wait is a constant 2 s: tries 1.5 s and 3.5 s after the stop.
        widened_s=0.0,
        stop_after_try_s=0.5,
    )
    return rig


async def _icom_serial_rig(
    radio_type: type[Ic705SerialRadio] | type[Ic7300SerialRadio], fake: CivSerialFake
) -> _Rig:
    device = "civ-serial-fake"  # synthetic node name; no real path is opened

    def new_radio() -> Ic705SerialRadio | Ic7300SerialRadio:
        link = SerialCivLink(
            device=device,
            open_serial_connection=rig.record(fake.open_serial_connection),
        )
        return radio_type(
            device=device, civ_link=link, _enumerate_serial_ports_fn=lambda: []
        )

    async def drop() -> None:
        fake._vanish_now()

    async def restore() -> None:
        fake._reappear_now()  # by the time this returns, not a loop turn later

    async def close() -> None:
        return None

    def ptt_writes(data: bytes) -> int:
        return sum(
            frame.command == 0x1C and frame.sub == 0 and frame.data == data
            for frame in fake.commands
        )

    rig = _Rig(
        new_radio,
        lambda: fake.ptt,
        lambda: setattr(fake, "_ptt", True),
        lambda: ptt_writes(b"\x00"),
        lambda: ptt_writes(b"\x01"),
        drop,
        restore,
        close,
        widened_s=3.5,
        stop_after_try_s=0.0,
        virtual_drain=True,
    )
    return rig


async def _yaesu_rig(returned_radio: FakeCatRadio | None = None) -> _Rig:
    fakes = [FakeCatRadio()]
    await fakes[0].start()
    # MOR-6619: the returned link listens from the start, like a real radio,
    # so restore() only repoints at it without yielding inside the drain.
    spare = returned_radio if returned_radio is not None else FakeCatRadio()
    await spare.start()

    def new_radio() -> YaesuCatRadio:
        radio = YaesuCatRadio(
            fakes[-1].device_url, profile="ftx1", audio_driver=FakeAudioDriver()
        )
        radio._transport.connect = rig.record(radio._transport.connect)
        return radio

    async def restore() -> None:
        spare._ptt = fakes[-1].ptt  # the same radio, as the loss left it
        fakes.append(spare)
        rig.radio._transport._device = spare.device_url

    async def close() -> None:
        for fake in fakes:
            await fake.stop()
        await spare.stop()

    def seen(command: str) -> int:
        return sum(fake.commands.count(command) for fake in fakes)

    rig = _Rig(
        new_radio,
        lambda: fakes[-1].ptt,
        lambda: setattr(fakes[-1], "_ptt", True),
        lambda: seen("TX0;"),
        lambda: seen("TX1;"),
        fakes[0].stop,
        restore,
        close,
        widened_s=3.5,
        stop_after_try_s=0.0,
    )
    return rig


async def _lan_icom_rig() -> _Rig:
    sim = MockIcomRadio(
        single_owner=True,
        stateful_ptt=True,
        ptt_on_session_loss="hold",
        unsolicited_civ=False,
        keepalive_hold_s=2.0,
    )
    await sim.start()

    def new_radio() -> IcomRadio:
        radio = IcomRadio(
            host="127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            model="IC-7610",
            auto_reconnect=True,
            watchdog_timeout=1.5,
        )
        mechanism = radio._session_mechanism
        mechanism.soft_reconnect_once = rig.record(mechanism.soft_reconnect_once)
        radio.connect = rig.record(radio.connect)
        return radio

    async def drop() -> None:
        sim._down_until = float("inf")  # answers nothing, on any port

    async def restore() -> None:
        sim._down_until = 0.0

    def writes(on: bool) -> int:
        return sum(state is on for _, state in sim.ptt_set_writes)

    rig = _Rig(
        new_radio,
        lambda: sim.ptt_on,
        lambda: sim._set_simulated_ptt(True, wire_set=False),
        lambda: writes(False),
        lambda: writes(True),
        drop,
        restore,
        sim.stop,
        widened_s=0.0,
        stop_after_try_s=0.0,
        # A returned LAN radio needs a new login first.
        link_back_s=0.5,
    )
    return rig


_RIGS: dict[str, Callable[[], Awaitable[_Rig]]] = {
    "rigctld": _rigctld_rig,
    "ic7300-serial": lambda: _icom_serial_rig(
        Ic7300SerialRadio, CivSerialFake(model="IC-7300")
    ),
    "ic705-serial": lambda: _icom_serial_rig(
        Ic705SerialRadio, CivSerialFake(model="IC-705", model_id=b"\xa4")
    ),
    "yaesu-cat": _yaesu_rig,
}


async def _start(rig: _Rig, config_path: Path, previous_exit_clean: bool) -> None:
    """One process start, in the CLI's order."""
    rig.radio = rig.new_radio()
    rig.composition = ManagedTxComposition(
        rig.radio, config_path=config_path, previous_exit_clean=previous_exit_clean
    )
    install_managed_tx_composition(rig.radio, rig.composition)
    rig.server = WebServer(
        rig.radio, WebConfig(host="127.0.0.1", port=0, discovery=False)
    )
    await rig.radio.connect()
    prepare_managed_tx_observation_generation(rig.server)
    await rig.composition.bind_state_store(rig.server.command_state_store)
    attach_managed_tx_composition(rig.server, rig.composition)
    await asyncio.wait_for(rig.server.start(), timeout=40)
    await await_until(
        lambda: (
            rig.composition.authority.snapshot_nowait().provider_generation is not None
        ),
        timeout=20,
        description="SETUP: a managed-TX provider",
    )


async def _quit(rig: _Rig) -> bool:
    """The CLI's drain; whether the exit is recorded as clean."""
    return await cli._shutdown_managed_tx_composition(rig.composition)


async def _end(rig: _Rig) -> None:
    try:
        await rig.server.stop()
    finally:
        await rig.radio.disconnect()


@asynccontextmanager
async def _running_rig(built: _Rig, tmp_path: Path) -> AsyncIterator[_Rig]:
    try:
        await _start(built, tmp_path / "tx.json", previous_exit_clean=True)
        yield built
    finally:
        try:
            await _quit(built)
        finally:
            try:
                await _end(built)
            finally:
                await built.close()


@pytest.fixture(params=list(_RIGS))
async def rig(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[_Rig]:
    build = _lan_icom_rig if request.param == "ic7610-lan" else _RIGS[request.param]
    async with _running_rig(await build(), tmp_path) as built:
        yield built


async def _key(rig: _Rig) -> None:
    await rig.composition.authority.transmit_on()
    await await_until(rig.keyed, timeout=10, description="SETUP: the radio keyed")


@pytest.mark.parametrize("rig", [*_RIGS, "ic7610-lan"], indirect=True)
async def test_link_returning_inside_the_drain_carries_the_owed_release(
    rig: _Rig,
) -> None:
    loop = asyncio.get_running_loop()
    await _key(rig)
    ons = rig.ons()
    await rig.lose_link()
    lost = loop.time()
    # A backend that never waits that long has no gap to miss the link in;
    # the row then goes on and must pass.
    while not rig.widened() and loop.time() - lost < _WIDEN_LIMIT_S:
        await asyncio.sleep(0.02)
    await asyncio.sleep(rig.stop_after_try_s)

    stopped = loop.time()
    async with (
        VirtualClock.on_running_loop()
        if rig.virtual_drain
        else contextlib.nullcontext()
    ) as clock:
        draining = asyncio.create_task(_quit(rig))
        if clock is not None:
            await clock.elapse(rig.link_back_s)
        else:
            await asyncio.sleep(rig.link_back_s)
        assert not draining.done(), "SETUP: the drain ended before the link was back"
        assert rig.composition.release_required, "SETUP: no release is owed"
        assert rig.keyed(), "SETUP: the radio is not keyed any more"
        back = loop.time() - stopped
        await rig.restore()
        if clock is not None:
            await clock.elapse_until(
                draining.done, limit=10.0, description="the drain to finish"
            )
        clean = await draining
        drained_s = loop.time() - stopped

    tries = [(round(at - stopped, 2), ok) for at, ok in rig.opens]
    assert not rig.keyed(), (
        f"RADIO LEFT KEYED: link lost {stopped - lost:.1f} s before the stop, back "
        f"{back:.2f} s after it, drain over at {drained_s:.2f} s; "
        f"tries to open the link, seconds from the stop: {tries}"
    )
    assert clean, f"released, but the exit is not clean; tries: {tries}"
    assert rig.ons() == ons, "a key was sent on the returned link"


class _SlowCatRadio(FakeCatRadio):
    async def _send(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        await asyncio.sleep(0.02)
        if not writer.is_closing():
            await super()._send(writer, data)


async def test_yaesu_drain_unkeys_a_slow_returned_radio_before_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    returned_radio = _SlowCatRadio()
    async with _running_rig(await _yaesu_rig(returned_radio), tmp_path) as rig:
        await _key(rig)
        await rig.lose_link()
        assert rig.composition.release_required, "SETUP: no release is owed"

        reopen = rig.radio.reopen_release_link
        restored = False

        async def restore_during_drain() -> None:
            nonlocal restored
            if not restored:
                await rig.restore()
                restored = True
            await reopen()

        monkeypatch.setattr(rig.radio, "reopen_release_link", restore_during_drain)
        clean = await _quit(rig)

        assert restored, "SETUP: the drain did not request a reopen"
        # The serial reopen sends no CAT commands. The first reply proves the
        # link, then the release must get the wire before any poll reads.
        assert returned_radio.commands[:2] == ("TX;", "TX0;")
        assert "TX1;" not in returned_radio.commands
        assert not rig.keyed()
        assert clean


async def test_quit_leaves_a_transmission_that_is_not_ours_alone(rig: _Rig) -> None:
    rig.key_at_radio()
    offs = rig.offs()
    await rig.lose_link()
    await rig.restore()
    opens = len(rig.opens)
    assert await _quit(rig)
    assert len(rig.opens) == opens, "the quit reopened the link for a foreign TX"
    assert rig.offs() == offs, "PTT-off written under a foreign transmission"
    assert rig.keyed()


@pytest.mark.parametrize("link", ["up", "lost"])
@pytest.mark.parametrize("rig", [*_RIGS, "ic7610-lan"], indirect=True)
async def test_quit_never_undoes_the_operators_disconnect(rig: _Rig, link: str) -> None:
    await _key(rig)
    if link == "lost":
        await rig.lose_link()
    await rig.radio.disconnect()
    if link == "lost":
        # The radio answers again: a try to open the link would now succeed.
        await rig.restore()
        assert rig.composition.release_required, "SETUP: no release is owed"
    rig.opens.clear()
    clean = await _quit(rig)
    assert clean is (link == "up")
    assert rig.opens == [], "the link was opened after the operator's disconnect"
    assert rig.keyed() is (link == "lost")


async def test_link_that_never_returns_is_told_and_released_at_the_next_start(
    rig: _Rig,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _key(rig)
    page = _WsKeyClient("127.0.0.1", rig.server.port)
    await page.connect()
    told = asyncio.create_task(
        page._until(
            lambda message: (
                message.get("name") == "managed_transmit_changed"
                and message["data"]["managedTransmit"]["lastError"] == _UNCONFIRMED
            )
        )
    )
    try:
        await rig.lose_link()
        with caplog.at_level(logging.ERROR, logger="rigplane.cli"):
            clean = await _quit(rig)
        assert not clean, "an unconfirmed release was recorded as a clean exit"
        assert rig.keyed()
        # The CLI stops the server at once: the page must have it by then.
        await rig.server.stop()
        await asyncio.wait_for(told, timeout=10)
    finally:
        told.cancel()
        await page.close()
    assert "unkey not confirmed within 3.0s" in caplog.text
    RadioContributor().contribute(SimpleNamespace(radio=rig.radio), tmp_path)
    report = json.loads((tmp_path / "radio.json").read_text(encoding="utf-8"))
    assert report["managed_transmit"]["last_error"] == _UNCONFIRMED

    await _end(rig)
    await rig.restore()
    offs = rig.offs()
    await _start(rig, tmp_path / "tx.json", previous_exit_clean=clean)
    if "rigctld" in request.node.callspec.id:
        # rigctld's reading carries no proof that it is fresh, and a start
        # writes nothing on such a reading (MOR-4186): it only warns.
        assert rig.offs() == offs
        return
    await await_until(
        lambda: not rig.keyed(), timeout=15, description="the next start to release"
    )


# Link back after the drain deadline stays keyed until the next start.
@pytest.mark.parametrize("rig", ["yaesu-cat", "ic7300-serial"], indirect=True)
async def test_link_back_after_the_drain_deadline_stays_keyed_until_next_start(
    rig: _Rig,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The link returns about 3.3 s after the quit, past the real 3 s CLI drain.

    Nothing was written on the returned link, the exit is not clean, and the
    radio stays keyed while nothing starts again. The user got the "unkey not
    confirmed" ERROR, and the next start releases it.

    Known limit: the radio can keep transmitting until RigPlane starts again
    or the radio's own time-out ends it.
    """
    loop = asyncio.get_running_loop()
    await _key(rig)
    offs = rig.offs()
    await rig.lose_link()
    lost = loop.time()
    while not rig.widened() and loop.time() - lost < _WIDEN_LIMIT_S:
        await asyncio.sleep(0.02)
    await asyncio.sleep(rig.stop_after_try_s)

    stopped = loop.time()
    with caplog.at_level(logging.ERROR, logger="rigplane.cli"):
        async with (
            VirtualClock.on_running_loop()
            if rig.virtual_drain
            else contextlib.nullcontext()
        ) as clock:
            draining = asyncio.create_task(_quit(rig))
            if clock is not None:
                await clock.elapse(3.3)
            else:
                await asyncio.sleep(3.3)
            assert draining.done(), (
                "SETUP: the drain is still waiting past its 3 s deadline"
            )
            back = loop.time() - stopped
            await rig.restore()
            clean = await draining
            assert not clean, (
                f"an unconfirmed release {back:.2f} s into the drain was "
                "recorded as a clean exit"
            )
            assert rig.offs() == offs, (
                "a PTT-off reached the radio although the link was still "
                f"down at the deadline, back {back:.2f} s into the drain"
            )
            assert rig.keyed(), (
                "the radio is not keyed any more although nothing released it"
            )
            assert "unkey not confirmed within 3.0s" in caplog.text, (
                "the user was not told the unkey is unconfirmed"
            )
            # Nothing starts again: the radio stays keyed.
            held_from = loop.time()
            if clock is not None:
                await clock.elapse(2.0)
            else:
                await asyncio.sleep(2.0)
            assert rig.keyed(), (
                "the radio released itself although nothing starts again"
            )
            held_s = loop.time() - held_from

    print(
        f"link back {back:.2f} s into the drain (past the 3 s deadline), "
        f"radio held keyed another {held_s:.2f} s, released at the next start"
    )
    await _end(rig)
    await _start(rig, tmp_path / "tx.json", previous_exit_clean=clean)
    await await_until(
        lambda: not rig.keyed(), timeout=15, description="the next start to release"
    )
    assert rig.offs() > offs, "the next start sent no PTT-off"
