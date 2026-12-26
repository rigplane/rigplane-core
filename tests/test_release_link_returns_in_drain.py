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
from rigplane.runtime.managed_tx_state import ActuationOperation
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


# ---------------------------------------------------------------------------
# MOR-6652: the owed release is written once when the shutdown drain deadline
# passes with the link back but the retry for the new generation never
# reached the actuator. The deadline is the test's own event, set from inside
# the authority dispatch for the new generation — between the retry reduce
# and the lane claim — never a sleep; the real 3 s drain timer is not what
# ends these drains, so no virtual clock is needed here.
# ---------------------------------------------------------------------------

_DID_NOT_COMPLETE = (
    "last release attempt did not complete and may not have reached the radio"
)


def _generation(rig: _Rig) -> int | None:
    return rig.composition.authority.snapshot_nowait().provider_generation


def _record_release_attempts(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, *, hang: Callable[[int], bool]
) -> tuple[asyncio.Event, list[int]]:
    """Record the provider generation of every FORCE_RECEIVE attempt.

    The attempt reaches the actuator (the lane records it as started on its
    provider generation) before ``hang`` decides whether it hangs there
    instead of writing, like a dead link swallowing the write. Returns the
    event fired when the first hung attempt reaches the actuator, and the
    provider generations of every FORCE_RECEIVE attempt in order.
    """
    radio = rig.radio
    real_actuate = radio.actuate
    started = asyncio.Event()
    seen: list[int] = []

    async def actuate(token, operation, *, is_current):
        if operation is ActuationOperation.FORCE_RECEIVE:
            seen.append(token.provider_generation)
            if hang(token.provider_generation):
                started.set()
                await asyncio.Future()
        return await real_actuate(token, operation, is_current=is_current)

    monkeypatch.setattr(radio, "actuate", actuate)
    return started, seen


def _arm_drain_deadline(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, gen0: int
) -> tuple[list[asyncio.Event], asyncio.Event]:
    """End the shutdown drain from inside the new-generation retry dispatch.

    Captures the composition shutdown's termination event, then sets it when
    the authority dispatches effects for a newer generation than ``gen0`` —
    between the retry reduce and the lane claim, so the retry never reaches
    the actuator and the drain ends on the test's own event. Returns the
    captured termination events and the deadline event the dispatch sets; an
    unset deadline means the new-generation retry never dispatched.
    """
    captured: list[asyncio.Event] = []
    deadline = asyncio.Event()
    real_shutdown = rig.composition.shutdown
    real_execute = rig.composition.authority._execute

    async def shutdown(termination):
        captured.append(termination)
        return await real_shutdown(termination)

    async def execute(effects, *, full_force):
        if captured and any(e.token.provider_generation != gen0 for e in effects):
            captured[0].set()  # the deadline
            deadline.set()
        return await real_execute(effects, full_force=full_force)

    monkeypatch.setattr(rig.composition, "shutdown", shutdown)
    monkeypatch.setattr(rig.composition.authority, "_execute", execute)
    return captured, deadline


async def _wait_for_condition(
    rig: _Rig,
    clock: VirtualClock | None,
    condition: Callable[[], Any],
    description: str,
) -> Any:
    """Wait for a condition on either clock: elapse the virtual one, await on real."""
    if clock is not None:
        return await clock.elapse_until(condition, limit=30, description=description)
    return await await_until(condition, timeout=30, description=description)


@pytest.mark.parametrize("rig", ["yaesu-cat", "ic7300-serial"], indirect=True)
async def test_shutdown_deadline_writes_owed_release_on_returned_link(
    rig: _Rig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
) -> None:
    """MOR-6652 defect, on Yaesu serial and an Icom one, RED without the fix.

    Keyed, the link is lost, and the quit starts with the link still down.
    The link comes back inside the drain, and the test's own event ends the
    drain from inside the authority dispatch for the new generation — between
    the retry reduce and the lane claim, so the retry never reaches the
    actuator. The fix then writes the owed release once on the new link.
    Without the fix nothing writes it and the radio stays keyed (TERMINATED
    either way).

    The attempt into the old dead link does not count: on the Icom rig the
    gen0 attempt reaches the actuator and is in ``seen``, and the proof is
    the ``gen1 in seen`` assertion below — the write on the new generation
    still happens. The Yaesu row asserts only the new-generation write: its
    dead link never actuates, so nothing is asserted about gen0 there.
    """
    await _key(rig)
    ons = rig.ons()
    offs = rig.offs()
    gen0 = _generation(rig)
    assert gen0 is not None
    _, seen = _record_release_attempts(rig, monkeypatch, hang=lambda _gen: False)
    captured, deadline = _arm_drain_deadline(rig, monkeypatch, gen0)
    await rig.lose_link()
    await await_until(
        lambda: _generation(rig) is None, timeout=20, description="SETUP: the dead link"
    )
    draining = asyncio.create_task(_quit(rig))
    await await_until(
        lambda: captured, timeout=20, description="SETUP: the shutdown to start"
    )
    await rig.restore()
    gen1 = await await_until(
        lambda: _generation(rig) not in (None, gen0) and _generation(rig),
        timeout=20,
        description="SETUP: the returned link",
    )
    assert gen1 is not None and gen1 != gen0
    with caplog.at_level(
        logging.WARNING, logger="rigplane.runtime.managed_tx_authority"
    ):
        clean = await asyncio.wait_for(draining, 20)
    assert deadline.is_set(), (
        "SETUP: the new-generation retry never dispatched, no deadline was set"
    )
    assert not clean, "the drain was recorded clean while the release was owed"
    assert not rig.keyed(), "RADIO LEFT KEYED: the last write never reached the radio"
    assert rig.offs() == offs + 1, "no single new PTT-off reached the returned link"
    assert rig.ons() == ons, "a key was sent on the returned link"
    assert seen.count(gen1) == 1, (
        "the old dead-link attempt counts after all: no single write on the new "
        f"link, saw {seen}"
    )
    if "ic7300" in request.node.callspec.id:
        assert gen0 in seen, (
            f"the old dead-link attempt never reached the actuator, saw {seen}"
        )
    else:
        assert "last release attempt" not in caplog.text, (
            "the released Yaesu row warned although its last write finished"
        )


@pytest.mark.parametrize("rig", ["ic7300-serial"], indirect=True)
async def test_shutdown_last_write_warns_when_it_cannot_finish(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-6652: the last write hangs past its bound, RED without the fix.

    The same scenario as the released row above: the link comes back inside
    the drain and the test's own event ends it from inside the authority
    dispatch for the new generation — between the retry reduce and the lane
    claim, so the retry never reaches the actuator. Every attempt on the new
    generation hangs (the backend queue never lets go), so the one last
    write the fix makes cannot finish either: exactly one call on the new
    generation, the result stays TERMINATED, the radio stays keyed, and one
    WARNING says the attempt may not have reached the radio.
    """
    await _key(rig)
    offs = rig.offs()
    gen0 = _generation(rig)
    assert gen0 is not None
    _, seen = _record_release_attempts(rig, monkeypatch, hang=lambda gen: gen != gen0)
    captured, deadline = _arm_drain_deadline(rig, monkeypatch, gen0)
    await rig.lose_link()
    await await_until(
        lambda: _generation(rig) is None, timeout=20, description="SETUP: the dead link"
    )
    with caplog.at_level(
        logging.WARNING, logger="rigplane.runtime.managed_tx_authority"
    ):
        draining = asyncio.create_task(_quit(rig))
        await await_until(
            lambda: captured, timeout=20, description="SETUP: the shutdown to start"
        )
        await rig.restore()
        gen1 = await await_until(
            lambda: _generation(rig) not in (None, gen0) and _generation(rig),
            timeout=20,
            description="SETUP: the returned link",
        )
        assert gen1 is not None and gen1 != gen0
        clean = await asyncio.wait_for(draining, 20)
    assert deadline.is_set(), (
        "SETUP: the new-generation retry never dispatched, no deadline was set"
    )
    assert not clean, "the drain was recorded clean while the release was owed"
    assert rig.keyed(), "the radio was released although no write ever finished"
    assert rig.offs() == offs, "a write reached the radio although all hung"
    assert seen == [gen0, gen1], (
        f"expected the old-link attempt plus exactly one hung last write, saw {seen}"
    )
    assert _DID_NOT_COMPLETE in caplog.text, (
        "no warning says the last attempt may not have reached the radio"
    )


@pytest.mark.parametrize("rig", ["ic7300-serial"], indirect=True)
async def test_shutdown_deadline_writes_nothing_twice(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MOR-6652 exactly-once: a current-generation attempt suppresses the write.

    The shutdown release reaches the actuator on the live link and hangs
    there, so at the deadline an attempt for what is owed now has already
    reached the actuator on the current generation. The fix writes nothing
    more: exactly one call, still TERMINATED, and no warning from the fix.
    """
    await _key(rig)
    offs = rig.offs()
    gen0 = _generation(rig)
    assert gen0 is not None
    started, seen = _record_release_attempts(rig, monkeypatch, hang=lambda _gen: True)
    async with VirtualClock.on_running_loop() as clock:
        draining = asyncio.create_task(_quit(rig))
        await _wait_for_condition(
            rig, clock, started.is_set, "SETUP: the shutdown release"
        )
        await _wait_for_condition(rig, clock, draining.done, "the drain to finish")
        clean = draining.result()
    assert not clean, "the drain was recorded clean while the release was owed"
    assert rig.keyed(), "SETUP: the hung release must leave the radio keyed"
    assert rig.offs() == offs, "a duplicate release reached the radio"
    assert seen == [gen0], f"expected exactly the one hung attempt, saw {seen}"
    assert "last release attempt" not in caplog.text, (
        "the fix wrote or warned although the current generation already saw one"
    )


async def test_shutdown_deadline_writes_nothing_foreign(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-6652/MOR-6200: a foreign transmission gets no write on the deadline branch.

    The operator keys at the radio, so the record is clean but the shutdown
    still queues an abort-fence cleanup: ``_start_abort_cleanup`` leaves its
    task behind and ``_wait_for_release_or_termination`` cannot return early.
    The wrapper sets the drain's termination event before the real
    composition shutdown runs, so the wait returns False and the deadline
    branch runs with a clean record — where the fix has nothing to write.
    """
    rig.key_at_radio()
    offs = rig.offs()
    _, seen = _record_release_attempts(rig, monkeypatch, hang=lambda _gen: False)

    deadline_calls = 0
    real_deadline_write = rig.composition.authority._write_release_after_drain_deadline

    async def record_deadline_write() -> None:
        nonlocal deadline_calls
        deadline_calls += 1
        await real_deadline_write()

    real_shutdown = rig.composition.shutdown

    async def shutdown_at_once(termination):
        termination.set()  # the deadline: the drain ends before any release
        return await real_shutdown(termination)

    monkeypatch.setattr(
        rig.composition.authority,
        "_write_release_after_drain_deadline",
        record_deadline_write,
    )
    monkeypatch.setattr(rig.composition, "shutdown", shutdown_at_once)
    assert not await _quit(rig), "SETUP: the forced deadline should end the drain"
    assert deadline_calls == 1, "the deadline branch never ran for the foreign TX"
    assert seen == [], f"a FORCE_RECEIVE reached the actuator: {seen}"
    assert rig.offs() == offs, "PTT-off written under a foreign transmission"
    assert rig.keyed(), "the foreign transmission is gone"
