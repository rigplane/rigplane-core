"""MOR-6111: a retry ending a fact-free generation must not drop sockets."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.command_service import (
    COMMAND_OUTCOME_INVALIDATED,
    command_intent_from_request,
)
from rigplane.core.exceptions import ConnectionError as RadioConnectionError
from rigplane.core.state_pipeline_contracts import Observation, SourceMetadata
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.controller_authority import ControllerError, ControllerTicket
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.runtime.radio_reconnect import reconnect_loop
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.runtime_helpers import store_has_radio_observation
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import attach_managed_tx_composition
from test_icom7610_serial_radio import (
    _drive_task,
    _FakeSerialCivLink,
    _FakeUsbAudioDriver,
    _pin_time_to_clock,
)
from test_managed_tx_failed_arm import ArmReadRadio
from test_managed_tx_production_fake_wire import (
    _drain_managed_positive_queue,
    _http_tx_command,
    _HttpWriter,
    _IcomActuator,
)
from test_web_server_coverage import (
    _register_two_sessions,
    _StubCommandExecutor,
    _wire_stub_command_service,
)


def _freeze_store_clock(server: WebServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server.command_state_store, "_freshness_clock", FreshnessClock(start=100.0)
    )


def _radio_answers(store: StateStore) -> None:
    store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=ObservedPtt.OFF,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=100.0,
            max_age=60,
        )
    )


def _attach(server: WebServer, name: str) -> tuple[str, ControllerTicket]:
    key = server._controller.acquire("browser")["controller_key"]
    assert isinstance(key, str)
    return key, server._controller.attach(key, "primary", name)


def _spy_revokes(server: WebServer, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    revokes: list[str] = []
    original = server._controller.revoke

    def spy(*, reason: str = "revoked") -> None:
        revokes.append(reason)
        original(reason=reason)

    monkeypatch.setattr(server._controller, "revoke", spy)
    return revokes


def _rig(server: WebServer, lose, recover, close=None) -> SimpleNamespace:
    async def _close() -> None:
        if close is not None:
            await close()

    return SimpleNamespace(server=server, lose=lose, recover=recover, close=_close)


class _YaesuLink:
    """CAT transport the test unplugs (reconnect raises) and replugs."""

    alive = False
    last_reply_monotonic = None

    def _maybe_reconnect_needed(self) -> bool:
        return True

    def reconnect_attempts(self) -> list:
        return []

    async def reconnect(self) -> None:
        if not self.alive:
            raise RadioConnectionError("cable out")
        self.connected = True


def _yaesu_rig() -> SimpleNamespace:
    radio = YaesuCatRadio("/dev/null", profile="ftx1", audio_driver=MagicMock())
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    store = server.command_state_store

    def poll(observations):
        return [store.apply(observation) for observation in observations]

    poller = YaesuCatPoller(radio, observation_callback=poll)
    poller.bind_provider_generation(
        capture=lambda: store.provider_generation,
        advance=store.begin_provider_generation,
    )
    link = _YaesuLink()
    radio._transport = link  # noqa: SLF001

    async def attempt(alive: bool) -> None:
        link.alive = alive
        await poller._try_reconnect()
        if alive:
            _radio_answers(store)

    return _rig(server, lambda: attempt(False), lambda: attempt(True))


def _icom_serial_rig(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> SimpleNamespace:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    cable_out = OSError("could not open port COM3: cable out")
    link = _FakeSerialCivLink(
        fail_connect=cable_out,
        answer_identity=True,
        model_id=0x94,
    )
    radio = Ic7300SerialRadio(
        device="COM3",
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
        _enumerate_serial_ports_fn=lambda: [],
    )
    radio._civ_min_interval = 0.001  # noqa: SLF001
    radio._civ_get_timeout = 0.05  # noqa: SLF001
    radio._SERIAL_IDENTITY_REREAD_BACKOFF_S = (0.05, 0.1, 0.2, 0.4)  # noqa: SLF001
    radio._SERIAL_IDENTITY_REREAD_STEADY_S = 0.5  # noqa: SLF001
    radio._SERIAL_WATCHDOG_INTERVAL_S = 0.01  # noqa: SLF001
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    radio._state_store = server.command_state_store  # noqa: SLF001

    async def _run(coro, description: str) -> None:
        task = asyncio.create_task(coro)
        await _drive_task(
            virtual_clock, task, total=5.0, step=0.01, description=description
        )
        await task

    async def lose() -> None:
        link._fail_connect = cable_out  # noqa: SLF001
        if radio.connected:
            await _run(radio.disconnect(), "the serial drop")
        with pytest.raises(RadioConnectionError):
            await radio.soft_reconnect()

    async def recover() -> None:
        link._fail_connect = None  # noqa: SLF001
        await _run(radio.soft_reconnect(), "the serial return")
        assert radio.connected is True
        _radio_answers(server.command_state_store)

    async def close() -> None:
        await _run(radio.disconnect(), "the serial teardown")

    return _rig(server, lose, recover, close)


def _icom_network_rig(monkeypatch, virtual_clock):
    radio = IcomRadio("test.invalid", model="IC-7300")
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    radio._state_store = server.command_state_store  # noqa: SLF001

    async def _dead_connect(*args: object, **kwargs: object) -> None:
        raise RadioConnectionError("cable out")

    monkeypatch.setattr(radio, "connect", _dead_connect)

    async def lose() -> None:
        radio._conn_state = RadioConnectionState.RECONNECTING
        before = server.command_state_store.provider_generation
        task = asyncio.create_task(reconnect_loop(radio))
        try:
            await virtual_clock.elapse_until(
                lambda: server.command_state_store.provider_generation > before,
                limit=10,
                description="the LAN reconnect attempt",
            )
        finally:
            radio._conn_state = RadioConnectionState.DISCONNECTED
            await virtual_clock.elapse(5.0)
            await task

    async def recover() -> None:
        _radio_answers(server.command_state_store)

    return _rig(server, lose, recover)


@pytest.fixture(params=["yaesu", "icom-serial", "icom-network"])
async def rig(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
) -> SimpleNamespace:
    if request.param == "icom-serial":
        built = _icom_serial_rig(monkeypatch, virtual_clock)
    elif request.param == "icom-network":
        built = _icom_network_rig(monkeypatch, virtual_clock)
    else:
        built = _yaesu_rig()
    built.family = request.param
    yield built
    await built.close()


@pytest.mark.timeout(30)
async def test_outage_retries_keep_sockets(
    rig: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loss after answers revokes once; empty retries, return, loss again."""
    server = rig.server
    _freeze_store_clock(server, monkeypatch)
    store = server.command_state_store
    revokes = _spy_revokes(server, monkeypatch)
    _radio_answers(store)
    _, first = _attach(server, "first")

    await rig.lose()
    with pytest.raises(ControllerError):
        server._controller.validate(first)
    assert revokes == ["revoked"]

    _, second = _attach(server, "second")
    for _ in range(3):
        await rig.lose()
    if rig.family == "yaesu":
        # The trap: "PTT unknown" is not a radio answer, so no new revoke.
        field = store.snapshot().field(OBSERVED_PTT_PATH)
        assert field.value is ObservedPtt.UNKNOWN
        assert field.source.source != "local_reconcile"
        assert store_has_radio_observation(store) is True
    server._controller.validate(second)
    assert revokes == ["revoked"]

    await rig.recover()
    server._controller.validate(second)
    assert revokes == ["revoked"]

    await rig.lose()
    with pytest.raises(ControllerError):
        server._controller.validate(second)
    assert revokes == ["revoked", "revoked"]


_boom = lambda generation: 1 / 0  # noqa: E731 -- always raises


@pytest.mark.timeout(30)
async def test_ended_generation_fact_lives_only_in_its_notification() -> None:
    """Known radio facts count; nesting is judged per generation ended."""
    for value, source, expected in [
        (ObservedPtt.OFF, "poll_response", True),
        (ObservedPtt.UNKNOWN, "poll_response", False),
        (None, "poll_response", False),
        (ObservedPtt.OFF, "local_reconcile", False),
    ]:
        store = StateStore()
        assert store.ended_generation_had_radio_facts is True
        seen: list[tuple[int, bool]] = []
        store.subscribe_provider_generation(_boom)
        store.subscribe_provider_generation(
            lambda generation: seen.append(
                (generation, store.ended_generation_had_radio_facts)
            )
        )
        meta = SourceMetadata(source, "test")
        store.apply_current(Observation(OBSERVED_PTT_PATH, value, meta, 100.0))
        store.begin_provider_generation()
        assert seen == [(1, expected)]
        assert store.ended_generation_had_radio_facts is True

    store = StateStore()
    seen = []

    def watch(generation: int) -> None:
        seen.append((generation, store.ended_generation_had_radio_facts))
        if generation == 1:
            store.begin_provider_generation()

    store.subscribe_provider_generation(watch)
    _radio_answers(store)
    store.begin_provider_generation()
    assert seen == [(1, True), (2, False)]
    assert store.ended_generation_had_radio_facts is True


@pytest.mark.timeout(30)
async def test_waiting_command_still_terminated_without_revoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command waiting during the outage is terminated at the attempt."""
    rig = _yaesu_rig()
    server = rig.server
    _freeze_store_clock(server, monkeypatch)
    revokes = _spy_revokes(server, monkeypatch)
    _, session = _attach(server, "issuer")
    issuer_q, bystander_q = _register_two_sessions(server)
    service = _wire_stub_command_service(server, _StubCommandExecutor())
    intent = command_intent_from_request(
        "set_freq",
        {"freq_hz": 14250000},
        source="websocket",
        command_id="cmd-mor6111-waiting",
        session_id="session-issuer",
    )
    await service.execute(intent)
    await rig.lose()
    assert revokes == []
    server._controller.validate(session)

    notification = issuer_q.get_nowait()
    assert notification["code"] == "commandLinkLost"
    assert issuer_q.get_nowait()["details"] == {"outcome": COMMAND_OUTCOME_INVALIDATED}
    assert bystander_q.empty()


def _tx_stack(tmp_path, *, blocking: bool):
    actuator = _IcomActuator()
    if not blocking:
        actuator.release_on.set()
    radio = ArmReadRadio("IC-7300", "unknown")
    composition = ManagedTxComposition(actuator, config_path=tmp_path / "mor6111.json")
    install_managed_tx_composition(radio, composition)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    server.command_queue.bind_connection_generation(lambda: radio)
    return radio, actuator, composition, server


async def _start_tx_stack(radio, composition, server):
    await composition.transport_ready(radio)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    return asyncio.create_task(_drain_managed_positive_queue(server))


async def _stop_tx_stack(drain, composition, server) -> None:
    drain.cancel()
    await asyncio.gather(drain, return_exceptions=True)
    await composition.shutdown(asyncio.Event())
    server._controller.revoke()
    await server._controller.settle()


async def _tx_raw(server: WebServer, operation: str) -> tuple[int, bytes]:
    raw = json.dumps({"operation": operation}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    writer = _HttpWriter()
    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers={"content-length": str(len(raw))},
        reader=reader,
    )
    return writer.status, bytes(writer.buffer).partition(b"\r\n\r\n")[2]


@pytest.mark.timeout(30)
async def test_ptt_pressed_while_radio_away_never_keys_on_return(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A press admitted while facts are held parks when the radio goes away."""
    radio, actuator, composition, server = _tx_stack(tmp_path, blocking=True)
    _freeze_store_clock(server, monkeypatch)
    drain = await _start_tx_stack(radio, composition, server)
    try:
        _, holder = _attach(server, "holder")
        _radio_answers(server.command_state_store)
        # The ON outlives its attempt budget on the held lane, so the press is
        # refused, not accepted (MOR-6617).
        status, _ = await _tx_raw(server, "transmit_on")
        assert status == 409
        await await_until(actuator.on_started.is_set, description="PTT reaches lane")
        server.command_state_store.begin_provider_generation()
        with pytest.raises(ControllerError):
            server._controller.validate(holder)
        _radio_answers(server.command_state_store)
        actuator.release_on.set()
        await await_until(
            lambda: (
                composition.authority.snapshot_nowait().state.pending_effect is None
            ),
            description="the parked transmit settling",
        )
        assert True not in actuator.wire
    finally:
        await _stop_tx_stack(drain, composition, server)


@pytest.mark.timeout(30)
async def test_session_living_through_outage_uses_radio_after_return(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 3: survivors of the outage key after the return, nobody else."""
    radio, actuator, composition, server = _tx_stack(tmp_path, blocking=False)
    _freeze_store_clock(server, monkeypatch)
    drain = await _start_tx_stack(radio, composition, server)
    try:
        revokes = _spy_revokes(server, monkeypatch)
        _, first = _attach(server, "first")
        _, second = _attach(server, "second")
        for _ in range(3):
            server.command_state_store.begin_provider_generation()
        server._controller.validate(first)
        server._controller.validate(second)
        assert revokes == []

        _radio_answers(server.command_state_store)
        await composition.transport_ready(object())
        await _http_tx_command(server, "transmit_on")
        await await_until(
            lambda: actuator.wire == [True], description="the returned radio keying"
        )
        await _http_tx_command(server, "force_off")
        await await_until(
            lambda: actuator.wire == [True, False],
            description="the returned radio unkeying",
        )
        server._controller.validate(first)
        server._controller.validate(second)
        assert revokes == []
    finally:
        await _stop_tx_stack(drain, composition, server)
