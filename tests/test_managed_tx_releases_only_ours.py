"""MOR-6200: Core releases by itself only a transmission of its own.

Every place that ends a transmission without being asked is driven twice, on
two rig profiles: with our key on (PTT-off is written) and with the operator
keying the radio at its front panel (nothing is written).

A radio keyed when the process starts is ``tests/test_mor4186_startup_unkey.py``
and ``tests/integration/test_start_after_previous_exit.py``.

FAKE RADIOS ONLY: the LAN simulator and the FTX-1 wire fake.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from _perf_helpers import fast_connect
from test_managed_tx_web_projection import _GatePort
from test_mor4186_startup_unkey import _YaesuStartupFake
from test_web_controller import remote

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.state_pipeline_contracts import Observation, SourceMetadata
from rigplane.core.state_store import StateStore
from rigplane.core.tx_observation import (
    OBSERVED_PTT_PATH,
    ObservedPtt,
    TxStateReading,
)
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxOutcome,
    ReleaseGivenUp,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom import MockIcomRadio

pytestmark = pytest.mark.timeout(60)

_Operation = ActuationOperation | AbortOperation


class _Ftx1(_YaesuStartupFake):
    """The FTX-1 fake, able to ignore PTT-off as a stuck transmitter does."""

    set_tuner_status = YaesuCatRadio.set_tuner_status

    ignore_off = False

    async def _read_atu_route(self) -> tuple[str, str, int, Callable[[], bool]]:
        return "0", "0", 0, lambda: True

    async def _write(self, command: str, **params: object) -> None:
        before = self.ptt_token
        await super()._write(command, **params)  # type: ignore[arg-type]
        if command == "set_ptt" and params["state"] == "0" and self.ignore_off:
            self.ptt_token = before


class _Ftx1UnreadableStart(_Ftx1):
    """The start cannot read PTT, as over a rigctld that refuses ``t``.

    The release write and its readback answer, and PTT reads answer again
    once ``unreadable`` is cleared.
    """

    unreadable = True

    async def read_transmit_state(self) -> TxStateReading:
        if self.unreadable:
            return TxStateReading(value=None, failure="timeout")
        return await _YaesuStartupFake.read_transmit_state(self)


@dataclass
class _Rig:
    composition: ManagedTxComposition
    store: StateStore
    #: Keys the radio with no command of ours: front panel, or its own keyer.
    key_at_radio: Callable[[], None]
    transmitting: Callable[[], bool]
    offs: Callable[[], int]
    set_tuner_status: Callable[[int], Awaitable[None]]


@pytest.fixture(params=["FTX-1", "IC-7610"])
async def rig(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[_Rig]:
    store = StateStore()
    store.begin_provider_generation()
    config_path = tmp_path / "tx.json"
    if request.param == "FTX-1":
        fake = _Ftx1()
        composition = ManagedTxComposition(fake, config_path=config_path)
        fake._local_tx_work = composition.local_tx_work_runner  # noqa: SLF001
        await composition.transport_ready(fake)
        await composition.bind_state_store(store)
        yield _Rig(
            composition,
            store,
            lambda: setattr(fake, "ptt_token", "1"),
            lambda: fake.ptt_token == "1",
            lambda: fake.set_ptt_writes.count("0"),
            fake.set_tuner_status,
        )
        await composition.shutdown(asyncio.Event())
        return
    sim = MockIcomRadio(stateful_ptt=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    composition = ManagedTxComposition(radio, config_path=config_path)
    install_managed_tx_composition(radio, composition)
    try:
        with fast_connect():
            await radio.connect()
        await composition.bind_state_store(store)
        yield _Rig(
            composition,
            store,
            lambda: sim._set_simulated_ptt(True, wire_set=False),  # noqa: SLF001
            lambda: sim.ptt_on,
            lambda: sum(1 for _, on in sim.ptt_set_writes if not on),
            radio.set_tuner_status,
        )
    finally:
        await composition.shutdown(asyncio.Event())
        await radio.disconnect()
        await sim.stop()


async def _disconnect(rig: _Rig) -> None:
    """The one step every backend's disconnect runs before it closes the port."""
    await rig.composition.release_command_path(
        rig.composition.command_path_identity, 5.0, eligible=True
    )


async def _quit(rig: _Rig) -> None:
    await rig.composition.shutdown(asyncio.Event())


async def _reconnect(rig: _Rig) -> None:
    """The link died without a word and a new session is up."""
    before = rig.composition.authority.snapshot_nowait().provider_generation
    rig.store.begin_provider_generation()
    await rig.composition.transport_ready(object())
    after = rig.composition.authority.snapshot_nowait().provider_generation
    assert after is not None and after != before


_AUTOMATIC = pytest.mark.parametrize(
    "act",
    [
        pytest.param(_disconnect, id="disconnect"),
        pytest.param(_quit, id="quit"),
        pytest.param(_reconnect, id="reconnect"),
    ],
)
_Act = Callable[[_Rig], Awaitable[None]]


def _assert_left_alone(rig: _Rig, offs_before: int) -> None:
    assert rig.offs() == offs_before, "PTT-off written under the operator's TX"
    assert rig.transmitting()


def _assert_released(rig: _Rig, offs_before: int) -> None:
    assert rig.offs() > offs_before
    assert not rig.transmitting()


@_AUTOMATIC
async def test_foreign_transmission_is_left_alone(rig: _Rig, act: _Act) -> None:
    rig.key_at_radio()
    before = rig.offs()
    await act(rig)
    _assert_left_alone(rig, before)


async def test_a_key_found_at_a_reconnect_is_read_but_not_released(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read stays: a link that does not answer it must fail right there."""
    radio = rig.composition._actuator  # noqa: SLF001
    read = radio.read_transmit_state
    found: list[bool | None] = []

    async def reading() -> TxStateReading:
        answer = await read()
        found.append(answer.value)
        return answer

    monkeypatch.setattr(radio, "read_transmit_state", reading)
    rig.key_at_radio()
    before = rig.offs()
    await _reconnect(rig)
    assert found == [True]
    _assert_left_alone(rig, before)


async def _retire_command_path(
    composition: ManagedTxComposition, identity: object
) -> None:
    """The step every backend's disconnect runs before it closes the port."""
    await composition.release_command_path(identity, 5.0, eligible=True)


async def _park_link(composition: ManagedTxComposition, identity: object) -> None:
    """The link goes away while its wire still answers, as a parked CI-V link."""
    await composition.transport_unavailable(identity)


@pytest.mark.parametrize(
    "edge",
    [
        pytest.param(_retire_command_path, id="disconnect"),
        pytest.param(_park_link, id="link-lost"),
    ],
)
async def test_a_confirmed_release_ends_the_startup_release(
    tmp_path: Path,
    edge: Callable[[ManagedTxComposition, object], Awaitable[None]],
) -> None:
    """MOR-6495 review: a release the radio confirmed as the link went away
    answers the start's open question, exactly as a connect does.

    The start could not read PTT, so whether the previous process left a key
    behind stayed open. The edge then wrote PTT-off and the radio confirmed
    it: nothing of the previous process is on the air any more. A client that
    keys the rig afterwards must not have its transmission cut by the next
    connect.
    """
    fake = _Ftx1UnreadableStart()
    store = StateStore()
    store.begin_provider_generation()
    composition = ManagedTxComposition(fake, config_path=tmp_path / "tx.json")
    fake._local_tx_work = composition.local_tx_work_runner  # noqa: SLF001
    try:
        await composition.transport_ready(fake)
        await composition.bind_state_store(store)
        assert not composition.startup_settled, "SETUP: the start could not read PTT"

        await edge(composition, fake)
        assert fake.set_ptt_writes == ["0"], "SETUP: the edge released once, confirmed"

        # Another client keys the rig while our link is down; we connect.
        fake.unreadable = False
        fake.ptt_token = "1"
        store.begin_provider_generation()
        await composition.transport_ready(object())
        assert fake.set_ptt_writes == ["0"], (
            "PTT-off written under the other client's TX"
        )
        assert fake.ptt_token == "1"
    finally:
        await composition.shutdown(asyncio.Event())


@_AUTOMATIC
async def test_our_own_key_is_released(rig: _Rig, act: _Act) -> None:
    outcome = await rig.composition.authority.ptt_down("client")
    assert outcome is ManagedTxOutcome.ACCEPTED
    assert rig.transmitting()
    before = rig.offs()
    await act(rig)
    _assert_released(rig, before)


@_AUTOMATIC
async def test_our_latched_transmit_is_released(rig: _Rig, act: _Act) -> None:
    outcome = await rig.composition.authority.transmit_on()
    assert outcome is ManagedTxOutcome.ACCEPTED
    assert rig.transmitting()
    before = rig.offs()
    await act(rig)
    _assert_released(rig, before)


@_AUTOMATIC
async def test_radio_still_playing_our_cw_or_tune_is_released(
    rig: _Rig, act: _Act
) -> None:
    """CW text and tune go through this runner; the radio then keys itself.

    No PTT intent ever shows them, and the command is long written when the
    link goes.
    """

    async def send(is_current: Callable[[], bool]) -> None:
        assert is_current()
        rig.key_at_radio()

    await rig.composition.local_tx_work_runner.run(send)
    assert rig.transmitting()
    before = rig.offs()
    await act(rig)
    _assert_released(rig, before)


@_AUTOMATIC
async def test_tuner_on_does_not_make_the_next_transmission_ours(
    rig: _Rig, act: _Act
) -> None:
    """ON passes the same runner as tune, but puts nothing on the air."""
    await rig.set_tuner_status(1)
    rig.key_at_radio()
    before = rig.offs()
    await act(rig)
    _assert_left_alone(rig, before)


@_AUTOMATIC
async def test_tune_started_by_us_is_released(rig: _Rig, act: _Act) -> None:
    await rig.set_tuner_status(2)
    rig.key_at_radio()  # the radio transmits by itself while it tunes
    before = rig.offs()
    await act(rig)
    _assert_released(rig, before)


async def test_a_lost_link_records_no_debt_for_a_clean_record(rig: _Rig) -> None:
    """A debt here would cut the operator's TX at the reconnect instead."""
    rig.key_at_radio()
    rig.store.begin_provider_generation()  # the link is gone, no session yet
    assert not rig.composition.release_required


async def test_a_lost_link_owes_the_release_of_our_cw_or_tune(rig: _Rig) -> None:
    async def send(_is_current: Callable[[], bool]) -> None:
        rig.key_at_radio()

    await rig.composition.local_tx_work_runner.run(send)
    rig.store.begin_provider_generation()
    assert rig.composition.release_required
    await rig.composition.transport_ready(object())
    assert not rig.composition.release_required


@_AUTOMATIC
async def test_cw_or_tune_ended_by_a_release_is_over(rig: _Rig, act: _Act) -> None:
    """A finished release after our CW: the next transmission is not ours."""

    async def send(_is_current: Callable[[], bool]) -> None:
        rig.key_at_radio()

    await rig.composition.local_tx_work_runner.run(send)
    assert await rig.composition.authority.force_off() is ManagedTxOutcome.ACCEPTED
    assert not rig.transmitting()
    rig.key_at_radio()
    before = rig.offs()
    await act(rig)
    _assert_left_alone(rig, before)


@_AUTOMATIC
async def test_cw_or_tune_started_while_a_release_finishes_is_released(
    rig: _Rig, act: _Act, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That release was for what came before: this transmission is still ours."""
    radio = rig.composition._actuator  # noqa: SLF001
    actuate = radio.actuate

    async def send(_is_current: Callable[[], bool]) -> None:
        rig.key_at_radio()

    async def cw_starts_after_the_write(
        token: EffectToken, operation: _Operation, *, is_current: Callable[[], bool]
    ) -> ActuationResult:
        result = await actuate(token, operation, is_current=is_current)
        if operation is ActuationOperation.FORCE_RECEIVE:
            await rig.composition.local_tx_work_runner.run(send)
        return result

    with monkeypatch.context() as finishing:
        finishing.setattr(radio, "actuate", cw_starts_after_the_write)
        assert await rig.composition.authority.force_off() is ManagedTxOutcome.ACCEPTED
    assert not rig.composition.release_required
    assert rig.transmitting()
    before = rig.offs()
    await act(rig)
    _assert_released(rig, before)


@_AUTOMATIC
async def test_a_release_still_owed_for_our_cw_or_tune_is_sent(
    rig: _Rig, act: _Act, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio = rig.composition._actuator  # noqa: SLF001

    async def send(_is_current: Callable[[], bool]) -> None:
        rig.key_at_radio()

    async def lost(
        _token: EffectToken, _operation: _Operation, *, is_current: Callable[[], bool]
    ) -> ActuationResult:
        del is_current
        return ActuationResult.UNCERTAIN

    await rig.composition.local_tx_work_runner.run(send)
    before = rig.offs()
    with monkeypatch.context() as silent:
        silent.setattr(radio, "actuate", lost)
        await rig.composition.authority.force_off()
        assert rig.composition.release_required
        assert rig.offs() == before
    await act(rig)
    _assert_released(rig, before)


async def test_an_asked_release_ends_a_foreign_transmission(rig: _Rig) -> None:
    rig.key_at_radio()
    before = rig.offs()
    assert await rig.composition.authority.force_off() is ManagedTxOutcome.ACCEPTED
    _assert_released(rig, before)


async def test_an_automatic_release_still_cancels_a_queued_key(rig: _Rig) -> None:
    """Nothing of ours is on the air, but a key on its way must not follow."""
    authority = rig.composition.authority
    never_ready = asyncio.get_running_loop().create_future()
    queued = authority.start_ptt_submission(True, "client", ready=never_ready)
    before = rig.offs()
    assert await authority.release_ours() is ManagedTxOutcome.ACCEPTED
    await asyncio.gather(queued, return_exceptions=True)
    assert (
        queued.cancelled()
        or queued.exception()
        or (queued.result().outcome is ManagedTxOutcome.REJECTED)
    )
    assert not rig.transmitting()
    assert rig.offs() == before


@pytest.mark.parametrize("rig", ["FTX-1"], indirect=True)
@_AUTOMATIC
async def test_key_whose_release_was_given_up_is_released(rig: _Rig, act: _Act) -> None:
    """Core stopped repeating an unconfirmed PTT-off: the key may still be ours."""
    authority = rig.composition.authority
    fake = rig.composition._actuator  # noqa: SLF001
    assert isinstance(fake, _Ftx1)
    assert await authority.ptt_down("client") is ManagedTxOutcome.ACCEPTED
    fake.ignore_off = True
    await authority.ptt_up("client")
    assert rig.transmitting()
    async with authority._lock:  # noqa: SLF001 -- the scheduler's own step
        given_up = authority._reduce_locked(ReleaseGivenUp())  # noqa: SLF001
    assert given_up.outcome is ManagedTxOutcome.APPLIED
    assert not given_up.state.release_required
    fake.ignore_off = False
    before = rig.offs()
    await act(rig)
    _assert_released(rig, before)
    if act is _reconnect:
        # The release is finished now, though its notice is still shown.
        rig.key_at_radio()
        before = rig.offs()
        await act(rig)
        _assert_left_alone(rig, before)


async def _remote_station(rig: _Rig) -> tuple[WebServer, str, object]:
    """A real web server in remote mode over this rig's authority."""
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    server._production_managed_tx_port = _GatePort(rig.composition.authority)
    server._controller_installed = True
    server._controller_enforcement_ready = True
    store = server.command_state_store
    store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=ObservedPtt.OFF,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=store._freshness_clock.now(),  # noqa: SLF001
            max_age=60,
        )
    )
    key, primary = await remote(server)
    return server, key, primary


async def _end_session(server: WebServer, _key: str) -> None:
    server._controller.disconnect_control("native")  # noqa: SLF001
    await server._controller.settle()  # noqa: SLF001


async def _stop_remote_audio(server: WebServer, key: str) -> None:
    controller = server._controller  # noqa: SLF001
    ticket, source = controller.attach(key, "auxiliary", "audio"), object()
    controller.claim_audio(ticket, source)
    await server._controller_audio_loss(ticket, source)  # noqa: SLF001
    assert controller.release_audio(ticket, source)


_REMOTE = pytest.mark.parametrize(
    "act",
    [
        pytest.param(_end_session, id="session-end"),
        pytest.param(_stop_remote_audio, id="audio-stop"),
    ],
)
_RemoteAct = Callable[[WebServer, str], Awaitable[None]]


async def _close(server: WebServer) -> None:
    server._controller.revoke()  # noqa: SLF001
    await server._controller.settle()  # noqa: SLF001


@_REMOTE
async def test_remote_end_leaves_a_foreign_transmission_alone(
    rig: _Rig, act: _RemoteAct
) -> None:
    server, key, _primary = await _remote_station(rig)
    rig.key_at_radio()
    before = rig.offs()
    try:
        await act(server, key)
        _assert_left_alone(rig, before)
    finally:
        await _close(server)


@_REMOTE
async def test_remote_end_releases_the_sessions_own_key(
    rig: _Rig, act: _RemoteAct
) -> None:
    server, key, primary = await _remote_station(rig)
    try:
        with server._controller.bind(primary):  # noqa: SLF001
            outcome = await rig.composition.authority.ptt_down("native")
        assert outcome is ManagedTxOutcome.ACCEPTED
        assert rig.transmitting()
        before = rig.offs()
        await act(server, key)
        _assert_released(rig, before)
    finally:
        await _close(server)
