import ast
import asyncio
import dataclasses
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from rigplane.core.radio_protocol import ManagedTxApi
from rigplane.capabilities import CAP_ANTENNA
from rigplane.core.command_dispatch import bind_command_intent
from rigplane.core.exceptions import CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.core.tx_observation import (
    OBSERVED_PTT_PATH,
    ObservedPtt,
    project_observed_ptt,
)
from rigplane.core.tx_safety import TxOutcome, TxOwner, TxSource
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.profiles import CwTextSendCancelledError
from rigplane.rig_loader import load_rig
from rigplane.runtime.managed_tx_authority import (
    RELEASE_CHECK_DELAY_S,
    ManagedTxAuthority,
    RadioTxReading,
    ReleaseVerdict,
)
from rigplane.runtime.managed_tx_effect_lane import ManagedTxActuator
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ReleasePlan,
)
from rigplane.runtime._poller_types import CommandQueue
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    ManagedTxCompositionPort,
    install_managed_tx_composition,
)
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    start_web_server,
)
from rigplane.profiles import resolve_radio_profile
from rigplane.web.radio_poller import RadioPoller
from test_managed_tx_authority import FakeClock, FakeWakeup, authority


class RecordingActuator:
    def __init__(self) -> None:
        self.operations: list[ActuationOperation | AbortOperation] = []

    async def actuate(
        self,
        _token: EffectToken,
        operation: ActuationOperation | AbortOperation,
        *,
        is_current: Callable[[], bool],
    ) -> ActuationResult:
        if not is_current():
            return ActuationResult.REJECTED
        self.operations.append(operation)
        return ActuationResult.ACCEPTED


class LegacyRadio:
    def __init__(self) -> None:
        self.raw_writes: list[bool] = []

    async def set_ptt(self, on: bool) -> None:
        self.raw_writes.append(on)


@pytest.mark.asyncio
async def test_one_identity_graph_is_installed_and_shared(tmp_path) -> None:
    actuator = RecordingActuator()
    composition = ManagedTxComposition(
        actuator, config_path=tmp_path / "managed-tx.json"
    )

    assert isinstance(actuator, ManagedTxActuator)
    assert isinstance(composition, ManagedTxCompositionPort)
    assert composition.authority._lane is composition._effect_lane
    assert composition.authority._abort_fence is composition._abort_fence
    assert composition.authority._config_store is composition._tot_config_store
    assert composition._effect_lane._actuator is actuator
    assert composition.local_tx_work_runner._abort_fence is composition._abort_fence

    radio = LegacyRadio()
    install_managed_tx_composition(radio, composition)
    assert radio._managed_tx_composition is composition
    assert radio.managed_tx is composition.legacy_supervisor

    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)
    server = SimpleNamespace(
        _radio=radio,
        _production_managed_tx_port=None,
        command_state_store=store,
        _config=SimpleNamespace(emit_startup_event=False),
    )
    attach_managed_tx_composition(server, composition)
    assert server._production_managed_tx_port is composition
    await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_transport_ready_during_shutdown_without_release_is_ignored(tmp_path):
    composition = ManagedTxComposition(
        RecordingActuator(), config_path=tmp_path / "managed-tx.json"
    )
    blocker = asyncio.Event()
    shutdown = asyncio.create_task(blocker.wait())
    composition._shutdown_task = shutdown
    try:
        await composition.transport_ready(object())
        assert composition.command_path_identity is None
    finally:
        blocker.set()
        await shutdown
        composition._shutdown_task = None
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_yaesu_install_shares_runner_and_poison_suppresses_queued_cw_chunks(
    tmp_path,
) -> None:
    radio = object.__new__(YaesuCatRadio)
    radio._local_tx_work = None
    # MOR-3678: an FTX-1 profile with send_cw_text enabled (KM then KY).
    rig = load_rig(Path(__file__).resolve().parents[1] / "rigs" / "ftx1.toml")
    radio._profile_cache = dataclasses.replace(
        rig, cw_text=dataclasses.replace(rig.cw_text, supported=True)
    ).to_profile()
    radio._cw_text_lock = asyncio.Lock()
    radio._cw_text_generation = 0
    # MOR-5649: the release sends one sync read (the profile's ``get_id``)
    # through the transport before its PTT readback, bounded by the
    # transport's read timeout; this wire answers it at once.
    radio._config = rig
    radio._transport = SimpleNamespace(
        timeout=1.0, query=AsyncMock(return_value="ID0840")
    )

    async def raw_set_ptt(_on: bool) -> None:
        raise AssertionError("raw PTT must be replaced")

    radio.set_ptt = raw_set_ptt
    queued = asyncio.Event()
    release = asyncio.Event()
    pending: list[tuple[str, Callable[[], bool] | None]] = []
    wire: list[str] = []

    async def delayed_write(
        command: str,
        *,
        is_current: Callable[[], bool] | None = None,
        **params: str,
    ) -> None:
        payload = params.get("mem", command)
        pending.append((payload, is_current))
        queued.set()
        await release.wait()
        if is_current is None or is_current():
            wire.append(payload)

    radio._write = delayed_write

    async def read_ptt_after_unkey(
        *,
        is_current: Callable[[], bool] | None = None,
        tier: object = None,
        timeout: float | None = None,
    ) -> bool:
        # MOR-2862: the confirming read answers like a radio that
        # accepted the unkey — receiving.
        del is_current, tier, timeout
        return False

    radio.read_ptt = read_ptt_after_unkey  # type: ignore[method-assign]
    composition = ManagedTxComposition(radio, config_path=tmp_path / "managed-tx.json")
    install_managed_tx_composition(radio, composition)

    assert radio._local_tx_work is composition.local_tx_work_runner
    assert radio._local_tx_work._abort_fence is composition._abort_fence
    with pytest.raises(RuntimeError, match="already installed"):
        install_managed_tx_composition(radio, composition)

    mismatched = object.__new__(YaesuCatRadio)
    mismatched._local_tx_work = object()
    mismatched.set_ptt = raw_set_ptt
    with pytest.raises(RuntimeError, match="local TX work runner"):
        install_managed_tx_composition(mismatched, composition)
    assert mismatched._local_tx_work is not composition.local_tx_work_runner

    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)
    sending = asyncio.create_task(radio.send_cw_text("A" * 48))
    await queued.wait()
    retiring = asyncio.create_task(composition.transport_unavailable(radio))
    await asyncio.sleep(0)
    release.set()
    await retiring

    # MOR-3700: the retired fence ends the send with a refusal.
    with pytest.raises(CwTextSendCancelledError, match="by a transmit abort$"):
        await sending
    assert pending
    assert pending[0][0] == "A" * 48
    assert pending[0][1] is not None
    assert "A" * 48 not in wire
    # Neither the KM text nor the KY that would play channel 5 reached
    # the wire; each queued write carried the stale-fence predicate.
    assert "5" not in wire
    assert all(check is not None for payload, check in pending if payload == "5")
    await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_legacy_on_fails_before_wire_but_off_uses_canonical_force_receive(
    tmp_path,
) -> None:
    actuator = RecordingActuator()
    radio = LegacyRadio()
    composition = ManagedTxComposition(
        actuator, config_path=tmp_path / "managed-tx.json"
    )
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)
    api = ManagedTxApi.bind(radio, TxOwner(TxSource.SDK, "legacy-cutover"))
    assert api is not None

    with pytest.raises(RuntimeError, match="legacy PTT ON is blocked"):
        await api.set_ptt(True)
    with pytest.raises(RuntimeError, match="raw PTT ON is blocked"):
        await radio.set_ptt(True)
    first = await api.set_ptt(False)
    await radio.set_ptt(False)
    second = await api.set_ptt(False)

    assert first.outcome is TxOutcome.IDEMPOTENT
    assert second.outcome is TxOutcome.IDEMPOTENT
    assert radio.raw_writes == []
    assert actuator.operations.count(ActuationOperation.FORCE_RECEIVE) == 3
    await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_installed_radio_requires_exact_port_and_active_event_before_listener(
    tmp_path,
) -> None:
    composition = ManagedTxComposition(
        RecordingActuator(), config_path=tmp_path / "managed-tx.json"
    )
    radio = LegacyRadio()
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    store.begin_provider_generation()
    server = SimpleNamespace(
        _radio=radio,
        _production_managed_tx_port=None,
        command_state_store=store,
        _config=SimpleNamespace(emit_startup_event=False),
    )

    with patch("asyncio.start_server", new_callable=AsyncMock) as listener:
        with pytest.raises(RuntimeError, match="not attached"):
            await start_web_server(server)
    listener.assert_not_awaited()

    await composition.bind_state_store(store)
    attach_managed_tx_composition(server, composition)
    with patch("asyncio.start_server", new_callable=AsyncMock) as listener:
        with pytest.raises(RuntimeError, match="not current"):
            await start_web_server(server)
    listener.assert_not_awaited()
    await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_unmanaged_web_ignores_dynamic_mock_attrs_but_rejects_attachments() -> (
    None
):
    class SlotOnlyRadio:
        __slots__ = ()

    with patch(
        "rigplane.web.web_startup._start_web_server", new_callable=AsyncMock
    ) as start:
        for radio in (MagicMock(), SlotOnlyRadio(), None):
            unmanaged = SimpleNamespace(
                _radio=radio, _config=SimpleNamespace(emit_startup_event=False)
            )
            await start_web_server(unmanaged)
    assert start.await_count == 3
    assert all(call.args[1] is None for call in start.await_args_list)

    attached_without_marker = SimpleNamespace(
        _radio=LegacyRadio(),
        _production_managed_tx_port=object(),
        _config=SimpleNamespace(emit_startup_event=False),
    )
    with pytest.raises(RuntimeError, match="not installed"):
        await start_web_server(attached_without_marker)


@pytest.mark.asyncio
async def test_web_only_validates_and_never_owns_composition_lifecycle() -> None:
    port = MagicMock()
    port.validate_state_store = MagicMock()
    port.shutdown = AsyncMock(side_effect=AssertionError("Web must not shut down TX"))
    radio = LegacyRadio()
    radio._managed_tx_composition = port
    store = StateStore()
    server = SimpleNamespace(
        _radio=radio,
        _production_managed_tx_port=None,
        command_state_store=store,
        _config=SimpleNamespace(emit_startup_event=False),
    )
    attach_managed_tx_composition(server, port)

    with (
        patch(
            "rigplane.web.web_startup._start_web_server", new_callable=AsyncMock
        ) as start,
        patch(
            "rigplane.web.web_startup._stop_web_server", new_callable=AsyncMock
        ) as stop,
    ):
        await start_web_server(server)
        from rigplane.web.web_startup import stop_web_server

        await stop_web_server(server)

    port.validate_state_store.assert_called_once_with(store)
    port.shutdown.assert_not_awaited()
    assert port.method_calls == [call.validate_state_store(store)]
    start.assert_awaited_once_with(server, port)
    stop.assert_awaited_once_with(server)


@pytest.mark.asyncio
async def test_observation_generation_drift_poisons_before_listener(tmp_path) -> None:
    composition = ManagedTxComposition(
        RecordingActuator(), config_path=tmp_path / "managed-tx.json"
    )
    radio = LegacyRadio()
    install_managed_tx_composition(radio, composition)
    store = StateStore()
    for _ in range(4):
        store.begin_provider_generation()
    await composition.transport_ready(radio)
    await composition.bind_state_store(store)
    server = SimpleNamespace(
        _radio=radio,
        _production_managed_tx_port=None,
        command_state_store=store,
        _config=SimpleNamespace(emit_startup_event=False),
    )
    attach_managed_tx_composition(server, composition)
    store.begin_provider_generation()

    with patch("asyncio.start_server", new_callable=AsyncMock) as listener:
        with pytest.raises(RuntimeError, match="provider is not current"):
            await start_web_server(server)

    listener.assert_not_awaited()
    assert composition._active_provider is None
    await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_pending_transport_passes_validation_but_mismatches_still_fail(
    tmp_path,
) -> None:
    """MOR-2876: no provider can exist while the radio's port is not open.

    With ``transport_pending`` the missing provider is accepted, but only
    after the store identity and observation generation checks, which
    still fail in that state. Without it, the same state is still refused
    (``test_installed_radio_requires_exact_port_and_active_event_before_listener``).
    """

    composition = ManagedTxComposition(
        RecordingActuator(), config_path=tmp_path / "managed-tx.json"
    )
    store = StateStore()
    store.begin_provider_generation()
    await composition.bind_state_store(store)

    composition.validate_state_store(store, transport_pending=True)
    with pytest.raises(RuntimeError, match="provider is not current"):
        composition.validate_state_store(store)
    with pytest.raises(RuntimeError, match="StateStore identity mismatch"):
        composition.validate_state_store(StateStore(), transport_pending=True)
    # Stands in for a generation change the composition has not seen yet.
    composition._observation_generation = store.provider_generation + 1
    with pytest.raises(RuntimeError, match="observation generation mismatch"):
        composition.validate_state_store(store, transport_pending=True)
    await composition.shutdown(asyncio.Event())


_ROOT = Path(__file__).parents[1]


def _observe_ptt(store: StateStore, clock: FakeClock, value: ObservedPtt) -> None:
    store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=value,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=clock.now,
            max_age=1_000.0,
            provider_generation=store.provider_generation,
        )
    )


def _observe_release_readback(store: StateStore, at: float, *, tx: bool) -> None:
    store.apply_current(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=tx,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=at,
            max_age=2.0,
            provider_generation=store.provider_generation,
        )
    )


async def _composition_with_pending_release(
    tmp_path: Path,
) -> tuple[ManagedTxComposition, FreshnessClock, StateStore]:
    clock = FreshnessClock(start=100.0)
    store = StateStore(freshness_clock=clock)
    composition = ManagedTxComposition(
        RecordingActuator(), config_path=tmp_path / "managed-tx.json"
    )
    managed = composition.authority
    managed._clock = composition._effect_lane._clock = clock.now
    managed._wakeup = FakeWakeup()
    await composition.bind_state_store(store)
    await composition.transport_ready(object())
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    assert managed.snapshot_nowait().last_release is None
    return composition, clock, store


async def _run_release_check(
    managed: ManagedTxAuthority, clock: FreshnessClock, released_at: float
) -> None:
    clock.advance(released_at + RELEASE_CHECK_DELAY_S - clock.now())
    # The check armed by the accepted key is due first, even after release.
    await managed._process_due()
    await managed._process_due()


@pytest.mark.asyncio
async def test_local_key_closes_the_pending_release_check(tmp_path: Path) -> None:
    composition, clock, store = await _composition_with_pending_release(tmp_path)
    managed = composition.authority
    try:
        released_at = clock.now()

        async def work(is_current: Callable[[], bool]) -> bool:
            return is_current()

        runner = composition.local_tx_work_runner
        assert await runner.run(work, keys_radio=False)
        assert managed.snapshot_nowait().last_release is None
        clock.advance(0.2)
        assert await runner.run(work)
        record = managed.snapshot_nowait().last_release
        assert record is not None
        assert record.reading is None
        assert record.verdict is ReleaseVerdict.UNVERIFIED
        _observe_release_readback(store, clock.now(), tx=True)
        assert composition.radio_tx_since(released_at)

        await _run_release_check(managed, clock, released_at)
        assert managed.snapshot_nowait().last_release == record
    finally:
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "observation_only", [False, True], ids=["reconnect", "observation"]
)
async def test_release_readback_is_bound_to_the_releasing_provider(
    tmp_path: Path, observation_only: bool
) -> None:
    composition, clock, store = await _composition_with_pending_release(tmp_path)
    managed = composition.authority
    try:
        released_at = clock.now()
        provider = managed.snapshot_nowait().provider_generation
        if observation_only:
            # Isolate observation invalidation from the authority provider change.
            unsubscribe = composition._unsubscribe
            assert unsubscribe is not None
            unsubscribe()
            store.begin_provider_generation()
            assert managed.snapshot_nowait().provider_generation == provider
        else:
            await composition.transport_ready(object())
            replacement = managed.snapshot_nowait().provider_generation
            assert replacement is not None and replacement != provider

        _observe_release_readback(store, clock.advance(0.2), tx=False)
        assert composition.radio_rx_since(released_at)
        await _run_release_check(managed, clock, released_at)
        record = managed.snapshot_nowait().last_release
        assert record is not None
        assert (record.reading, record.verdict) == (
            RadioTxReading.UNAVAILABLE,
            ReleaseVerdict.UNVERIFIED,
        )
    finally:
        await composition.shutdown(asyncio.Event())


async def _managed_tx_signature(
    managed: ManagedTxAuthority, clock: FakeClock
) -> dict[str, object]:
    projection = await managed.snapshot()
    state = projection.state
    return {
        "intent_kind": state.intent.kind,
        "owner_token": state.intent.owner_token,
        "release_plan": state.release_plan,
        "release_required": state.release_required,
        "tx_started_at": state.tx_started_at_monotonic,
        "tot_deadline": state.tot_deadline_monotonic,
        "configured_tot": projection.configured_tot_seconds,
        "remaining_tot": projection.remaining_tot_seconds,
        "retry_due": managed._retry_due,
        "retry_delay": managed._retry_delay,
        "provider_generation": projection.provider_generation,
        "clock_now": clock.now,
    }


async def test_managed_descriptor_admission_ignores_observed_ptt_discriminator() -> (
    None
):
    signatures: list[dict[str, object]] = []
    refusal_messages: list[str] = []
    admitted_results: list[object] = []
    for observed_ptt in (ObservedPtt.OFF, ObservedPtt.ON, ObservedPtt.UNKNOWN):
        managed, clock, _, _, _, _ = authority()
        try:
            assert await managed.ptt_down("same-owner") is ManagedTxOutcome.ACCEPTED
            before_observation = await _managed_tx_signature(managed, clock)
            assert before_observation == {
                "intent_kind": ManagedTxIntentKind.PTT,
                "owner_token": "same-owner",
                "release_plan": ReleasePlan.PTT_RELEASE,
                "release_required": True,
                "tx_started_at": 100.0,
                "tot_deadline": 110.0,
                "configured_tot": 10.0,
                "remaining_tot": 10.0,
                "retry_due": None,
                "retry_delay": 2.0,
                "provider_generation": 7,
                "clock_now": 100.0,
            }

            store = StateStore(freshness_clock=FreshnessClock(start=clock.now))
            store.begin_provider_generation()
            _observe_ptt(store, clock, observed_ptt)
            assert project_observed_ptt(store.snapshot()) is observed_ptt
            after_observation = await _managed_tx_signature(managed, clock)
            assert after_observation == before_observation

            radio = SimpleNamespace(
                profile=resolve_radio_profile(model="IC-7300"),
                capabilities={CAP_ANTENNA},
                set_antenna_1=AsyncMock(),
                set_civ_output_ant=AsyncMock(),
            )
            poller = RadioPoller(
                radio,
                CommandQueue(),
                state_store=store,
                managed_tx_authority=managed,
            )
            antenna = bind_command_intent(
                "set_antenna_1", {"on": True}, source="websocket"
            )
            with pytest.raises(CommandError, match="transmit authority") as refusal:
                await poller._execute(antenna)  # noqa: SLF001
            refusal_messages.append(str(refusal.value))
            radio.set_antenna_1.assert_not_awaited()
            after_refusal = await _managed_tx_signature(managed, clock)
            assert after_refusal == after_observation

            tx_safe = bind_command_intent(
                "set_civ_output_ant", {"enabled": False}, source="websocket"
            )
            admitted_results.append(await poller._execute(tx_safe))  # noqa: SLF001
            radio.set_civ_output_ant.assert_awaited_once_with(on=False)
            after_admission = await _managed_tx_signature(managed, clock)
            assert after_admission == after_refusal
            signatures.append(after_admission)
        finally:
            await managed.force_off()
            await managed.close()

    assert signatures[0] == signatures[1] == signatures[2]
    assert refusal_messages[0] == refusal_messages[1] == refusal_messages[2]
    assert admitted_results == [None, None, None]


def _function_source(path: Path, name: str) -> str:
    source = path.read_text()
    tree = ast.parse(source)
    node = next(
        item
        for item in ast.walk(tree)
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and item.name == name
    )
    segment = ast.get_source_segment(source, node)
    assert segment is not None
    return segment


def test_observed_ptt_mutation_cannot_hide_in_admission_or_retry() -> None:
    authority_path = _ROOT / "src/rigplane/runtime/managed_tx_authority.py"
    for name in ("admit_managed_write", "_refresh_retry_locked"):
        source = _function_source(authority_path, name)
        assert "OBSERVED_PTT_PATH" not in source
        assert "_current_rf_state" not in source
        assert "RfState" not in source


def test_one_managed_write_leaf_and_three_positive_ingress_memberships() -> None:
    calls: list[tuple[str, str]] = []
    submissions: list[tuple[str, str, str]] = []
    for path in (_ROOT / "src/rigplane").rglob("*.py"):
        source = path.read_text()
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            relative = str(path.relative_to(_ROOT))
            if node.func.attr == "admit_managed_write":
                calls.append((relative, ast.get_source_segment(source, node) or ""))
            if (
                node.func.attr
                in {
                    "start_ptt_submission",
                    "start_transmit_on_submission",
                }
                and relative != "src/rigplane/runtime/managed_tx_authority.py"
            ):
                state = (
                    ast.unparse(node.args[0])
                    if node.func.attr == "start_ptt_submission"
                    else ""
                )
                submissions.append((relative, node.func.attr, state))

    assert calls == [
        (
            "src/rigplane/core/command_dispatch.py",
            "managed_tx_authority.admit_managed_write(intent)",
        )
    ]
    assert sorted(submissions) == [
        ("src/rigplane/runtime/managed_tx_submission.py", "start_ptt_submission", "on"),
        ("src/rigplane/web/handlers/control.py", "start_ptt_submission", "False"),
        ("src/rigplane/web/handlers/control.py", "start_ptt_submission", "True"),
        ("src/rigplane/web/server.py", "start_transmit_on_submission", ""),
    ]


def test_every_managed_enqueue_stamps_the_consumer_connection_generation() -> None:
    sources = {
        "web descriptor": _function_source(
            _ROOT / "src/rigplane/web/handlers/control.py", "_execute_intent"
        ),
        "web PTT": _function_source(
            _ROOT / "src/rigplane/web/handlers/control.py", "_enqueue_managed_ptt"
        ),
        "HTTP TRANSMIT_ON": _function_source(
            _ROOT / "src/rigplane/web/server.py", "_handle_http_managed_tx"
        ),
        "rigctld PTT producer": _function_source(
            _ROOT / "src/rigplane/rigctld/server.py", "_handle_client"
        ),
        "rigctld PTT enqueue": _function_source(
            _ROOT / "src/rigplane/runtime/managed_tx_submission.py",
            "execute_managed_ptt",
        ),
        "rigctld tuner": _function_source(
            _ROOT / "src/rigplane/rigctld/handler.py", "_execute_managed_tuner"
        ),
    }
    for ingress, source in sources.items():
        assert "connection_generation" in source, ingress
    for ingress in (
        "web descriptor",
        "web PTT",
        "HTTP TRANSMIT_ON",
        "rigctld PTT producer",
        "rigctld tuner",
    ):
        assert "capture_connection_generation" in sources[ingress], ingress
