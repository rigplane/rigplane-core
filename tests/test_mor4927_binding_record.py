"""MOR-4927: Core records whether it keyed the current managed-TX binding.

The owner rule: a key made outside RigPlane is the user's responsibility;
RigPlane owes a "TX release unconfirmed" warning only for a key it made
itself. Core therefore keeps one record — "Core keyed this binding" — written
by one helper (``ManagedTxAuthority.record_key_on_binding``) from every key
path, and reports it, with a per-process ``instanceId`` and the authority's
own binding generation, on ``GET /api/v1/info`` and the force_off reply.

On a binding Core never keyed, Core's own link-loss release records no
release debt when its force_receive cannot be confirmed; once Core keyed the
binding, the debt is kept exactly as before. The MOR-4186 start-up readback
and the explicit HTTP force_off are unchanged.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_managed_tx_authority import authority as make_authority
from test_mor4186_startup_unkey import _YaesuStartupFake

from rigplane.core.state_store import StateStore
from rigplane.core.types import CivFrame
from rigplane.runtime.local_tx_work import LocalTxWorkRunner
from rigplane.runtime.managed_tx_authority import ManagedTxAuthority, ManagedTxBinding
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import (
    ActuationResult,
    ManagedTxIntentKind,
    ManagedTxOutcome,
)
from rigplane.runtime.radio import CoreRadio, IcomRadio
from rigplane.web.server import PROCESS_INSTANCE_ID, WebConfig, WebServer


class _Writer:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    @property
    def status(self) -> int:
        return int(self.buffer.split(b" ", 2)[1])

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.buffer.split(b"\r\n\r\n", 1)[1] or b"{}")


def _server(managed: object) -> WebServer:
    server = WebServer(None, WebConfig(host="127.0.0.1", port=0))
    server._production_managed_tx_port = type(  # noqa: SLF001
        "_Port", (), {"authority": managed}
    )()
    return server


async def _force_off_reply(server: WebServer) -> tuple[int, dict[str, Any]]:
    body = json.dumps({"operation": "force_off"}).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    writer = _Writer()
    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers={"content-length": str(len(body))},
        reader=reader,
    )
    return writer.status, writer.payload


async def _info(server: WebServer) -> dict[str, Any]:
    writer = _Writer()
    await server._handle_http(writer, "GET", "/api/v1/info", headers={})  # noqa: SLF001
    assert writer.status == 200
    return writer.payload


async def _dispose(managed: ManagedTxAuthority) -> None:
    """End an authority that may still owe a release (no radio to confirm it)."""

    async def retire(_generation: int) -> None:
        return None

    termination = asyncio.Event()
    termination.set()
    await managed.shutdown(retire_provider=retire, termination=termination)


async def _terminate(composition: ManagedTxComposition) -> None:
    termination = asyncio.Event()
    termination.set()
    await composition.shutdown(termination)


def _spy_record(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count calls of the one writer of the record, keeping its behaviour."""
    calls: list[int] = []
    original = ManagedTxAuthority.record_key_on_binding

    def spy(self: ManagedTxAuthority) -> None:
        calls.append(self._generation_high_water)  # noqa: SLF001
        original(self)

    monkeypatch.setattr(ManagedTxAuthority, "record_key_on_binding", spy)
    return calls


# ---------------------------------------------------------------------------
# The record and its one writer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_binding_starts_unkeyed_and_a_new_binding_starts_unkeyed_again() -> None:
    managed, *_ = make_authority(generation=7)
    assert managed.binding() == ManagedTxBinding(7, live=True, keyed=False)

    assert await managed.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
    assert await managed.ptt_up("seat") is ManagedTxOutcome.ACCEPTED
    assert managed.binding() == ManagedTxBinding(7, live=True, keyed=True)

    await managed.provider_unavailable()
    assert managed.binding() == ManagedTxBinding(7, live=False, keyed=True)
    await managed.provider_available(8)
    assert managed.binding() == ManagedTxBinding(8, live=True, keyed=False)
    await _dispose(managed)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["ptt", "transmit_on"])
async def test_every_managed_key_goes_through_the_one_helper(
    monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """Web PTT, rigctld ``T 1``, TCI ``trx`` and Pro's PTT all submit a PTT
    to the authority; web/HTTP ``transmit_on`` submits a latched transmit."""
    calls = _spy_record(monkeypatch)
    managed, *_ = make_authority(generation=3)
    if entry == "ptt":
        assert await managed.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
    else:
        assert await managed.transmit_on() is ManagedTxOutcome.ACCEPTED
    assert calls and set(calls) == {3}
    assert managed.binding().keyed
    await _dispose(managed)


@pytest.mark.asyncio
async def test_a_release_alone_never_marks_the_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _spy_record(monkeypatch)
    managed, *_ = make_authority(generation=3)
    assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
    assert calls == []
    assert not managed.binding().keyed
    await _dispose(managed)


@pytest.mark.asyncio
async def test_local_tx_work_runner_reports_each_run_before_the_work() -> None:
    order: list[str] = []
    runner = LocalTxWorkRunner(TxAbortFence(), on_start=lambda: order.append("record"))

    async def work(_is_current: Callable[[], bool]) -> str:
        order.append("work")
        return "done"

    assert await runner.run(work) == "done"
    assert order == ["record", "work"]


def _icom_radio() -> CoreRadio:
    radio = CoreRadio("127.0.0.1", model="IC-7300")
    radio._check_connected = lambda: None  # noqa: SLF001
    return radio


def _ack() -> CivFrame:
    return CivFrame(to_addr=0xE0, from_addr=0x94, command=0xFB)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["cw_text", "atu_tune"])
async def test_icom_local_tx_work_marks_the_binding_through_the_one_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    calls = _spy_record(monkeypatch)
    radio = _icom_radio()
    composition = ManagedTxComposition(radio, config_path=tmp_path / "m.json")
    install_managed_tx_composition(radio, composition)
    radio._send_civ_raw = AsyncMock(return_value=_ack())  # noqa: SLF001
    try:
        assert not composition.authority.binding().keyed
        if entry == "cw_text":
            await radio.send_cw_text("CQ")
        else:
            await radio.set_tuner_status(2)
        assert len(calls) == 1
        assert composition.authority.binding().keyed
    finally:
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["cw_text", "atu_tune"])
async def test_yaesu_local_tx_work_marks_the_binding_through_the_one_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    from test_fenced_local_tx_providers import _fenced_radio

    calls = _spy_record(monkeypatch)
    radio = _fenced_radio(None)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "y.json")
    install_managed_tx_composition(radio, composition)
    try:
        if entry == "cw_text":
            await radio.send_cw_text("CQ")
        else:
            await radio.set_tuner_status(2)
        assert len(calls) == 1
        assert composition.authority.binding().keyed
    finally:
        await composition.shutdown(asyncio.Event())


# ---------------------------------------------------------------------------
# Link loss: no new debt on a binding Core never keyed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_link_loss_release_on_an_unkeyed_binding_records_no_debt() -> None:
    managed, _, _, _, _, lane = make_authority(generation=5)
    lane.results.append(ActuationResult.UNCERTAIN)
    submission = await managed.submit_link_loss_release()
    await submission.wait_settlement()
    await managed.provider_unavailable()
    state = (await managed.snapshot()).state
    assert state.intent.kind is ManagedTxIntentKind.RX
    assert not state.release_required
    assert lane.effects[-1].operation.value == "force_receive"
    await _dispose(managed)


@pytest.mark.asyncio
async def test_link_loss_release_on_a_keyed_binding_keeps_the_debt() -> None:
    managed, _, _, _, _, lane = make_authority(generation=5)
    assert await managed.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
    assert await managed.ptt_up("seat") is ManagedTxOutcome.ACCEPTED
    lane.results.append(ActuationResult.UNCERTAIN)
    submission = await managed.submit_link_loss_release()
    await submission.wait_settlement()
    await managed.provider_unavailable()
    assert (await managed.snapshot()).state.release_required
    await _dispose(managed)


@pytest.mark.asyncio
async def test_link_loss_release_keeps_a_debt_already_owed() -> None:
    """The MOR-4186 start-up debt (a radio found keyed) is never dropped."""
    managed, *_ = make_authority(generation=None)
    owed = await managed.submit_force_off()
    assert owed.outcome is ManagedTxOutcome.ACCEPTED
    assert (await managed.snapshot()).state.release_required
    submission = await managed.submit_link_loss_release()
    await submission.wait_settlement()
    assert (await managed.snapshot()).state.release_required
    await _dispose(managed)


@pytest.mark.asyncio
async def test_explicit_force_off_on_an_unkeyed_binding_still_owes_the_release() -> (
    None
):
    managed, _, _, _, _, lane = make_authority(generation=5)
    lane.results.append(ActuationResult.UNCERTAIN)
    submission = await managed.submit_force_off()
    await submission.wait_settlement()
    assert (await managed.snapshot()).state.release_required
    await _dispose(managed)


# ---------------------------------------------------------------------------
# HTTP: /info and the force_off reply carry the binding record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_force_off_reply_names_the_latest_binding() -> None:
    managed, *_ = make_authority(generation=4)
    server = _server(managed)
    await managed.provider_unavailable()
    status, reply = await _force_off_reply(server)
    assert status == 202
    assert reply == {
        "ok": True,
        "operation": "force_off",
        "result": "pending",
        "instanceId": PROCESS_INSTANCE_ID,
        "bindingGeneration": 4,
        "keyedOnBinding": False,
    }
    # The explicit force_off still queues the deferred release.
    assert (await managed.snapshot()).state.release_required
    await _dispose(managed)


@pytest.mark.asyncio
async def test_force_off_reply_reports_a_keyed_binding() -> None:
    managed, *_ = make_authority(generation=4)
    assert await managed.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
    assert await managed.ptt_up("seat") is ManagedTxOutcome.ACCEPTED
    status, reply = await _force_off_reply(_server(managed))
    assert status == 202
    assert reply["keyedOnBinding"] is True
    assert reply["bindingGeneration"] == 4
    await _dispose(managed)


@pytest.mark.asyncio
async def test_station_status_names_this_process() -> None:
    server = WebServer(None, WebConfig(host="127.0.0.1", port=0))
    assert server._station_status_payload()["instanceId"] == PROCESS_INSTANCE_ID  # noqa: SLF001
    info = await _info(server)
    # The decision ids travel on the ready signal, not on /api/v1/info.
    assert "instanceId" not in info and "bindingGeneration" not in info


# ---------------------------------------------------------------------------
# Two radio profiles: Icom CI-V simulator and the FTX-1
# ---------------------------------------------------------------------------


async def _icom_simulator_composition(tmp_path: Path) -> tuple[Any, ...]:
    from _perf_helpers import fast_connect
    from rigplane_testkit.icom import MockIcomRadio

    sim = MockIcomRadio(stateful_ptt=True)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-7610",
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "icom.json")
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    store.begin_provider_generation()
    with fast_connect():
        await radio.connect()
    await composition.bind_state_store(store)
    return sim, radio, composition, store


def _dead_civ_wire(radio: IcomRadio, monkeypatch: pytest.MonkeyPatch) -> None:
    """The radio went away: no CI-V answer, so the release readback fails."""

    async def no_answer(*_args: object, **_kwargs: object) -> None:
        raise TimeoutError("no CI-V answer")

    monkeypatch.setattr(radio, "_send_civ_raw", no_answer)
    monkeypatch.setattr(radio, "read_transmit_state", no_answer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "keyed", [False, True], ids=["never-keyed", "keyed-then-unkeyed"]
)
async def test_icom_simulator_link_loss_with_uncertain_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyed: bool
) -> None:
    sim, radio, composition, _store = await _icom_simulator_composition(tmp_path)
    authority = composition.authority
    server = _server(authority)
    try:
        ready_binding = authority.binding()
        assert ready_binding.live and not ready_binding.keyed
        if keyed:
            assert await authority.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
            assert sim.ptt_on is True
            assert await authority.ptt_up("seat") is ManagedTxOutcome.ACCEPTED
            assert sim.ptt_on is False

        _dead_civ_wire(radio, monkeypatch)
        await composition.transport_unavailable(radio._civ_transport)  # noqa: SLF001

        state = (await authority.snapshot()).state
        assert state.last_actuation is not None
        assert state.last_actuation.result is ActuationResult.UNCERTAIN
        assert state.release_required is keyed
        status, reply = await _force_off_reply(server)
        assert status == 202
        assert (reply["instanceId"], reply["bindingGeneration"]) == (
            PROCESS_INSTANCE_ID,
            ready_binding.generation,
        )
        assert reply["keyedOnBinding"] is keyed
    finally:
        monkeypatch.undo()
        await _terminate(composition)
        await radio.disconnect()
        await sim.stop()


class _YaesuDeadLinkFake(_YaesuStartupFake):
    """FTX-1 over fake wire primitives; ``link_up`` False answers nothing."""

    def __init__(self) -> None:
        super().__init__(ptt_token="0")
        self.link_up = True

    async def read_ptt_token(self, **kwargs: Any) -> str:
        if not self.link_up and kwargs.get("is_current") is not None:
            from rigplane.backends.yaesu_cat.transport import CatTimeoutError

            raise CatTimeoutError("no answer")
        return await super().read_ptt_token(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "keyed", [False, True], ids=["never-keyed", "keyed-then-unkeyed"]
)
async def test_ftx1_link_loss_and_reconnect(tmp_path: Path, keyed: bool) -> None:
    fake = _YaesuDeadLinkFake()
    composition = ManagedTxComposition(fake, config_path=tmp_path / "ftx1.json")
    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(fake)
    await composition.bind_state_store(store)
    authority = composition.authority
    try:
        first = authority.binding()
        if keyed:
            assert await authority.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
            assert await authority.ptt_up("seat") is ManagedTxOutcome.ACCEPTED
        fake.link_up = False
        await composition.transport_unavailable(fake)
        assert (await authority.snapshot()).state.release_required is keyed
        assert authority.binding() == ManagedTxBinding(
            first.generation, live=False, keyed=keyed
        )

        fake.link_up = True
        store.begin_provider_generation()
        await composition.transport_ready(object())
        rebound = authority.binding()
        assert rebound.live and not rebound.keyed
        assert rebound.generation is not None and first.generation is not None
        assert rebound.generation > first.generation
        state = (await authority.snapshot()).state
        assert not state.release_required
        rekey = await authority.submit_ptt(True, "seat")
        assert rekey.outcome is ManagedTxOutcome.ACCEPTED
        await rekey.wait_settlement()
    finally:
        await composition.shutdown(asyncio.Event())


# ---------------------------------------------------------------------------
# The ready signal: the state ``connection`` record carries the binding ids
# ---------------------------------------------------------------------------


def _radio_server(managed: object | None) -> WebServer:
    from types import SimpleNamespace

    from rigplane.profiles import resolve_radio_profile

    profile = resolve_radio_profile(model="IC-7300")
    radio = SimpleNamespace(
        model=profile.model,
        profile=profile,
        capabilities=set(profile.capabilities),
        connected=True,
        control_connected=True,
        radio_ready=True,
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    if managed is not None:
        server._production_managed_tx_port = type(  # noqa: SLF001
            "_Port", (), {"authority": managed}
        )()
    return server


def _state_connection(server: WebServer) -> dict[str, Any]:
    _snapshot, body = server._build_public_state_for_delivery()  # noqa: SLF001
    return body["connection"]


@pytest.mark.asyncio
async def test_state_connection_record_carries_the_live_binding_ids() -> None:
    managed, *_ = make_authority(generation=6)
    server = _radio_server(managed)
    connection = _state_connection(server)
    assert connection["instanceId"] == PROCESS_INSTANCE_ID
    assert connection["bindingGeneration"] == 6
    assert "radioReady" in connection

    await managed.provider_unavailable()
    assert _state_connection(server)["bindingGeneration"] is None
    await managed.provider_available(7)
    assert _state_connection(server)["bindingGeneration"] == 7
    await _dispose(managed)


@pytest.mark.asyncio
async def test_state_connection_record_without_an_authority_has_no_binding() -> None:
    server = _radio_server(None)
    connection = _state_connection(server)
    assert connection["instanceId"] == PROCESS_INSTANCE_ID
    assert "bindingGeneration" not in connection


@pytest.mark.asyncio
async def test_a_binding_change_pushes_the_state_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    managed, *_ = make_authority(generation=6)
    server = _radio_server(managed)
    managed.subscribe_changes(server._on_managed_tx_changed)  # noqa: SLF001
    pushed: list[object] = []
    monkeypatch.setattr(
        server,
        "_broadcast_state_update",
        lambda: pushed.append(_state_connection(server)["bindingGeneration"]),
    )
    server._control_event_queues.add(object())  # type: ignore[arg-type]  # noqa: SLF001
    assert _state_connection(server)["bindingGeneration"] == 6  # a delivered baseline

    await managed.provider_unavailable()
    for _ in range(3):
        await asyncio.sleep(0)
    await managed.provider_available(7)
    for _ in range(3):
        await asyncio.sleep(0)
    # A change with the same binding (a key) pushes nothing new.
    assert await managed.ptt_down("seat") is ManagedTxOutcome.ACCEPTED
    for _ in range(3):
        await asyncio.sleep(0)
    assert pushed == [None, 7]
    server._control_event_queues.clear()  # noqa: SLF001
    await _dispose(managed)
