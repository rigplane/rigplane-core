from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from importlib import import_module

import pytest

from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.tx_observation import TxStateReading
from rigplane.core.tx_safety import RadioTx, TxOutcome, TxOwner, TxSource
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.diagnostics.contributor import BundleContext
from rigplane.diagnostics.contributors.logs import LogsContributor
from rigplane.profiles import resolve_radio_profile
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.runtime.managed_tx_state import ActuationOperation, ActuationResult
from rigplane.runtime.managed_tx_submission import ManagedPttTracker
from rigplane.testing.timing import VirtualClock
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import attach_managed_tx_composition
from test_icom7610_serial_radio import (
    _FakeSerialCivLink,
    _connect_driven,
    _disconnect_driven,
    _drive_task,
    _elapse_until,
)
from test_managed_tx_production_fake_wire import (
    _drain_managed_positive_queue,
    _http_tx_command,
    _wait_for_settlement,
)
from test_startup_state_gate import _TcpRigctldServer
from tx_observation_fakes import ScriptedCatTransport


class ArmReadRadio:
    def __init__(self, model: str, failure: str) -> None:
        self.profile = resolve_radio_profile(model=model)
        self.model = self.profile.model
        self.capabilities = set(self.profile.capabilities)
        self.connected = self.radio_ready = True
        self.failure = failure
        self.reads = 0
        self.operations = []

    async def set_ptt(self, _on: bool) -> None:
        raise AssertionError("raw PTT bypass")

    def abort_applicable(self, _operation) -> bool:
        # A CW-less voice fake: like the rigctld client, no abort primitive
        # exists, so the release lane must not dispatch one (MOR-4352).
        return False

    async def read_transmit_state(self) -> TxStateReading:
        self.reads += 1
        if self.failure == "exception":
            raise TimeoutError("unpublishable provider detail")
        return TxStateReading(value=None, failure="timeout")

    async def actuate(self, _token, operation, *, is_current):
        if not is_current():
            return ActuationResult.REJECTED
        self.operations.append(operation)
        return ActuationResult.ACCEPTED


async def stack(tmp_path, model="IC-705", failure="unknown", *, radio=None):
    radio = radio if radio is not None else ArmReadRadio(model, failure)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server.command_queue.bind_connection_generation(lambda: radio)
    await composition.transport_ready(radio)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    handler = RigctldHandler(
        radio,
        RigctldConfig(),
        state_store=server.command_state_store,
        managed_tx_authority=composition.authority,
        command_queue=server.command_queue,
        command_service=server._http_command_service,
    )
    return radio, composition, server, handler


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7610", "FTX-1"])
@pytest.mark.parametrize("ingress", ["web", "rigctld"])
@pytest.mark.parametrize("failure", ["unknown", "exception"])
async def test_failed_arm_does_not_delay_key_or_release(
    tmp_path, virtual_clock, model, ingress, failure
):
    radio, composition, server, handler = await stack(tmp_path, model, failure)
    drain = asyncio.create_task(_drain_managed_positive_queue(server))
    tracker = ManagedPttTracker()

    async def tx_command(command: str) -> None:
        if ingress == "web":
            operation = "transmit_on" if command == "T 1" else "force_off"
            task = asyncio.ensure_future(_http_tx_command(server, operation))
        elif command == "T 1":
            submission, ready = tracker.begin_key(
                composition.authority,
                owner="cat",
                on=True,
                expires_at_monotonic=asyncio.get_running_loop().time() + 10.0,
                connection_generation=radio,
            )
            task = asyncio.ensure_future(
                handler.execute(
                    parse_line(b"T 1"),
                    session_id="cat",
                    ptt_submission=submission,
                    ptt_ready=ready,
                )
            )
        else:
            submission, _ready = tracker.begin_key(
                composition.authority,
                owner="cat",
                on=False,
                expires_at_monotonic=asyncio.get_running_loop().time() + 10.0,
                connection_generation=None,
            )
            task = asyncio.ensure_future(
                handler.execute(
                    parse_line(b"T 0"),
                    session_id="cat",
                    ptt_submission=submission,
                )
            )
        await _drive_task(
            virtual_clock,
            task,
            total=10,
            step=0.01,
            description=f"managed TX {command} through the {ingress} ingress",
        )
        if ingress == "rigctld":
            assert (await task).ok

    async def settle(description: str) -> None:
        task = asyncio.ensure_future(_wait_for_settlement(composition))
        await _drive_task(
            virtual_clock, task, total=5, step=0.01, description=description
        )
        await task

    try:
        await virtual_clock.elapse(5)
        assert radio.reads == 1
        assert radio.operations == []
        for _ in range(2):
            await tx_command("T 1")
            on = (
                ActuationOperation.TRANSMIT_ON
                if ingress == "web"
                else ActuationOperation.PTT_ON
            )
            await settle("the key to settle")
            assert radio.operations[-1] is on
            await tx_command("T 0")
            await settle("the release to settle")
            assert radio.operations[-1] is ActuationOperation.FORCE_RECEIVE
        assert radio.operations == [on, ActuationOperation.FORCE_RECEIVE] * 2
        assert radio.reads == 1
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        await composition.shutdown(asyncio.Event())


async def test_arm_errors_are_info_sanitized_and_in_support_logs(
    tmp_path, virtual_clock, caplog
):
    log_path = tmp_path / "rigplane.log"
    file_handler = logging.FileHandler(log_path)
    logger = logging.getLogger("rigplane")
    logger.addHandler(file_handler)
    try:
        with caplog.at_level(logging.INFO, logger="rigplane"):
            radio, composition, _server, _handler = await stack(
                tmp_path, failure="exception"
            )
            try:
                await virtual_clock.elapse(5)
                assert radio.reads == 1
                assert radio.operations == []
                records = [
                    r for r in caplog.records if "managed TX arming" in r.message
                ]
                assert len(records) == 1
                assert records[0].levelno == logging.INFO
                assert "read_transmit_state" in records[0].getMessage()
                assert "IC-705" in records[0].getMessage()
                assert records[0].exc_info is None
                assert "unpublishable" not in records[0].getMessage()
                out = tmp_path / "support"
                out.mkdir()
                context = BundleContext(
                    radio=radio,
                    config_dir=tmp_path,
                    log_dir=tmp_path,
                    user_description=None,
                    issue_ref=None,
                    contact_email=None,
                    contact_callsign=None,
                    submission_id="failed-arm",
                    generated_at_unix=0,
                )
                LogsContributor().contribute(context, out)
                support_log = (out / "rigplane.log").read_text()
                assert support_log.count("managed TX arming") == 1
                assert "unpublishable" not in support_log
            finally:
                await composition.shutdown(asyncio.Event())
    finally:
        logger.removeHandler(file_handler)
        file_handler.close()


async def _daemon_stack(tmp_path, fake, model):
    radio = RigctldClientRadio(host=fake.host, port=fake.port, timeout=0.5, model=model)
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    await radio.connect()
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    server.command_queue.bind_connection_generation(lambda: radio)
    await composition.bind_state_store(server.command_state_store)
    attach_managed_tx_composition(server, composition)
    return radio, composition, server


@pytest.mark.parametrize("model", ["IC-7300", "FTX-1"])
@pytest.mark.parametrize("teardown", ["disconnect", "shutdown"])
async def test_silent_daemon_read_timeout_cannot_lose_teardown_off(
    tmp_path, model, teardown
):
    fake = _TcpRigctldServer(silent="t")
    await fake.start()
    radio = composition = None
    drain = None
    try:
        radio, composition, server = await _daemon_stack(tmp_path, fake, model)
        drain = asyncio.create_task(_drain_managed_positive_queue(server))
        assert fake.t_commands == 1
        assert fake.connections == 2
        assert radio._ptt_read_demoted
        await _http_tx_command(server, "transmit_on")
        await _wait_for_settlement(composition)
        assert fake.tx_commands[-1] == "T 1"
        async with VirtualClock.on_running_loop() as clock:
            await clock.elapse(5)
        assert await radio.get_freq() == 14074000
        assert fake.t_commands == 1
        if teardown == "disconnect":
            await radio.disconnect()
        else:
            await composition.shutdown(asyncio.Event())
        assert fake.tx_commands[-1] == "T 0"
        assert fake.t_commands == 1
    finally:
        if drain is not None:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        if composition is not None:
            termination = asyncio.Event()
            termination.set()
            await composition.shutdown(termination)
        if radio is not None:
            await radio.disconnect()
        await fake.stop()


async def test_polling_recovers_and_positive_tx_still_refuses(tmp_path):
    fake = _TcpRigctldServer(refuse="t")
    await fake.start()
    radio = composition = None
    drain = None
    try:
        radio, composition, server = await _daemon_stack(tmp_path, fake, "IC-7300")
        drain = asyncio.create_task(_drain_managed_positive_queue(server))
        generation = composition._active_provider.provider_generation
        assert composition.authority.radio_tx_refusal_nowait() is None
        fake.refuse = None
        fake._ANSWERS = {**fake._ANSWERS, "t": ("1",)}

        def publish(observations):
            for observation in observations:
                server._http_command_service.apply_observation(observation)

        poller = radio.create_observation_poller(callback=publish)
        poller.bind_provider_generation(
            capture=lambda: server.command_state_store.provider_generation
        )
        await poller._poll_medium()
        assert composition._active_provider.provider_generation == generation
        assert composition.authority.radio_tx_refusal_nowait() is not None
        handler = RigctldHandler(
            radio,
            RigctldConfig(),
            state_store=server.command_state_store,
            managed_tx_authority=composition.authority,
            command_queue=server.command_queue,
            command_service=server._http_command_service,
        )
        tracker = ManagedPttTracker()
        loop = asyncio.get_running_loop()
        submission, ready = tracker.begin_key(
            composition.authority,
            owner="cat",
            on=True,
            expires_at_monotonic=loop.time() + 10.0,
            connection_generation=radio,
        )
        response = await handler.execute(
            parse_line(b"T 1"),
            session_id="cat",
            ptt_submission=submission,
            ptt_ready=ready,
        )
        assert not response.ok
        assert "T 1" not in fake.tx_commands
        # A positive TX readback refuses the key, but the unkey still writes
        # OFF (MOR-5567 rule 2): whatever Core believes, the OFF goes out.
        submission, _ready = tracker.begin_key(
            composition.authority,
            owner="cat",
            on=False,
            expires_at_monotonic=loop.time() + 10.0,
            connection_generation=None,
        )
        response = await handler.execute(
            parse_line(b"T 0"), session_id="cat", ptt_submission=submission
        )
        assert response.ok
        await _wait_for_settlement(composition)
        assert fake.tx_commands[-1] == "T 0"
    finally:
        if drain is not None:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        # The fake's release confirmation must observe RX after its OFF.
        fake._ANSWERS = {**fake._ANSWERS, "t": ("0",)}
        if composition is not None:
            await composition.shutdown(asyncio.Event())
        if radio is not None:
            await radio.disconnect()
        await fake.stop()


async def test_yaesu_recovered_tx_reaches_authority_through_polling(tmp_path):
    radio = YaesuCatRadio("/dev/fake", profile="ftx1")
    wire = ScriptedCatTransport(radio)
    wire.answer = "silence"
    path = FieldPath.global_("tx_state", "ptt")
    profile = radio.profile
    acquisition = profile.state_acquisition
    assert acquisition is not None
    radio._profile_cache = replace(
        profile,
        state_acquisition=replace(
            acquisition,
            capabilities=tuple(
                item for item in acquisition.capabilities if item.path == path
            ),
            field_policies={path: acquisition.policy_for(path)},
        ),
    )
    _, composition, server, handler = await stack(tmp_path, radio=radio)
    drain = asyncio.create_task(_drain_managed_positive_queue(server))
    tracker = ManagedPttTracker()
    loop = asyncio.get_running_loop()

    async def execute(command: bytes):
        submission, ready = tracker.begin_key(
            composition.authority,
            owner="cat",
            on=command == b"T 1",
            expires_at_monotonic=loop.time() + 10.0,
            connection_generation=radio if command == b"T 1" else None,
        )
        return await handler.execute(
            parse_line(command),
            session_id="cat",
            ptt_submission=submission,
            ptt_ready=ready,
        )

    try:
        assert composition.authority.radio_tx_refusal_nowait() is None
        generation = composition._active_provider.provider_generation

        def publish(observations):
            for observation in observations:
                server._http_command_service.apply_observation(observation)

        poller = radio.create_observation_poller(callback=publish)
        poller.bind_provider_generation(
            capture=lambda: server.command_state_store.provider_generation
        )
        wire.answer = "tx_cat"
        await poller._emit_medium_observations()
        assert composition._active_provider.provider_generation == generation
        assert composition.authority.radio_tx_refusal_nowait() is not None
        assert not (await execute(b"T 1")).ok
        assert "!TX1;" not in wire.wire
        # A positive TX readback refuses the key, but the unkey still writes
        # OFF (MOR-5567 rule 2): whatever Core believes, the OFF goes out.
        wire.answer = "rx"
        assert (await execute(b"T 0")).ok
        await _wait_for_settlement(composition)
        assert "!TX0;" in wire.wire
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)
        wire.answer = "rx"
        await composition.shutdown(asyncio.Event())
        await radio.disconnect()


class _PttWire(_FakeSerialCivLink):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.on_written = asyncio.Event()
        self.on_cancelled = asyncio.Event()
        self.finish_on = asyncio.Event()
        self.finish_on.set()
        self.read_written = asyncio.Event()

    async def send_written(self, frame, *, is_current=None):
        await super().send_written(frame, is_current=is_current)
        parsed = parse_civ_frame(frame)
        if parsed.command == 0x1C and parsed.sub == 0:
            if not parsed.data:
                self.read_written.set()
            elif parsed.data == b"\x01":
                self.on_written.set()
                try:
                    await self.finish_on.wait()
                except asyncio.CancelledError:
                    self.on_cancelled.set()
                    await self.finish_on.wait()

    @property
    def ptt_writes(self):
        return [
            bool(frame.data[0])
            for raw in self.sent_frames
            if (frame := parse_civ_frame(raw)).command == 0x1C
            and frame.sub == 0
            and frame.data
        ]


@pytest.fixture(
    params=[
        (Ic705SerialRadio, 0xA4),
        (Ic7300SerialRadio, 0x94),
        (Icom7610SerialRadio, 0x98),
    ]
)
async def silent_serial(request, monkeypatch, virtual_clock):
    for name in (
        "rigplane.runtime.radio",
        "rigplane.runtime._civ_rx",
        "rigplane.core.civ",
        "rigplane.backends._icom_serial_base",
        "rigplane.runtime.managed_radio_runtime",
    ):
        module = import_module(name)
        virtual_clock.scope_to(monkeypatch, module)
        monkeypatch.setattr(module, "asyncio", asyncio)
    cls, model_id = request.param
    link = _PttWire(model_id=model_id)
    radio = cls(
        device="/dev/fake", civ_link=link, _enumerate_serial_ports_fn=lambda: []
    )
    await _connect_driven(radio, virtual_clock, total=10)
    # Serial connects arm only a mounted composition; the supervisor under
    # test here is armed by ``CoreRadio._complete_connect`` on the legacy
    # path, so drive that same entry point explicitly. The silent link fails
    # the arm probe — the failed arm must still publish a ready provider
    # with an UNKNOWN TX state (MOR-5567).
    arm = asyncio.create_task(radio._arm_managed_tx())
    await _drive_task(
        virtual_clock,
        arm,
        total=10,
        step=0.01,
        description="the managed TX arm past a silent PTT probe",
    )
    await arm
    try:
        assert radio.tx_snapshot.provider_ready
        assert radio.tx_snapshot.radio_tx is RadioTx.UNKNOWN
        yield radio, link
    finally:
        link.finish_on.set()
        await _disconnect_driven(radio, virtual_clock)


async def test_post_key_real_read_timeout_preserves_wire_off(
    silent_serial, virtual_clock
):
    radio, link = silent_serial
    runtime = radio._managed_tx_runtime
    owner = TxOwner(TxSource.SDK, "timeout")
    generation = radio.tx_snapshot.provider_generation
    for _ in range(2):
        keyed = asyncio.create_task(runtime.request_on(owner))
        await _drive_task(
            virtual_clock,
            keyed,
            total=5,
            step=0.01,
            description="unanswered post-key PTT read",
        )
        assert (await keyed).outcome is TxOutcome.ACCEPTED
        assert radio.tx_snapshot.provider_ready
        assert radio.tx_snapshot.provider_generation == generation
        assert radio.tx_snapshot.active_attempt is None
        released = asyncio.create_task(
            runtime.request_off(owner, radio.tx_snapshot.lease_id)
        )
        await _drive_task(
            virtual_clock,
            released,
            total=5,
            step=0.01,
            description="OFF followed by unanswered confirmation",
        )
        await released
        assert link.ptt_writes[-2:] == [True, False]
        assert radio.tx_snapshot.lease_id is None
    assert link.ptt_writes == [True, False, True, False]


@pytest.mark.parametrize(
    "teardown", ["soft_disconnect", "disconnect", "_shutdown_managed_tx"]
)
async def test_serial_teardown_sends_off_even_when_core_observes_rx(
    silent_serial, virtual_clock, teardown
):
    radio, link = silent_serial
    link.queue_response(
        build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, 0x1C, sub=0, data=b"\x00")
    )
    await _elapse_until(
        virtual_clock,
        lambda: radio.tx_snapshot.radio_tx is RadioTx.OFF,
        total=5,
        step=0.01,
        description="the RX observation to land",
    )
    stopping = asyncio.create_task(getattr(radio, teardown)())
    await _drive_task(
        virtual_clock,
        stopping,
        total=7,
        step=0.01,
        description="unconditional OFF before serial teardown",
    )
    await stopping
    assert link.ptt_writes == [False]


async def test_delayed_pre_key_off_cannot_suppress_release(
    silent_serial, virtual_clock
):
    radio, link = silent_serial
    runtime = radio._managed_tx_runtime
    # Let the failed startup probe's reply debt expire before the next read.
    await virtual_clock.elapse(radio._civ_runtime._ptt_reply_ledger.lifetime + 0.01)
    link.read_written.clear()
    prekey = asyncio.create_task(radio.read_transmit_state())
    keyed = released = None
    try:
        await _elapse_until(
            virtual_clock,
            link.read_written.is_set,
            total=5,
            step=0.01,
            description="the pre-key read to reach the wire",
        )
        link.finish_on.clear()
        owner = TxOwner(TxSource.SDK, "delayed")
        keyed = asyncio.create_task(runtime.request_on(owner))
        await _elapse_until(
            virtual_clock,
            link.on_written.is_set,
            total=5,
            step=0.01,
            description="the key write to reach the wire",
        )
        released = asyncio.create_task(
            runtime.request_off(owner, radio.tx_snapshot.lease_id)
        )
        await _elapse_until(
            virtual_clock,
            link.on_cancelled.is_set,
            total=5,
            step=0.01,
            description="the release to cancel the in-flight key write",
        )
        link.queue_response(
            build_civ_frame(
                CONTROLLER_ADDR, radio._radio_addr, 0x1C, sub=0, data=b"\x00"
            )
        )
        await _elapse_until(
            virtual_clock,
            lambda: radio.tx_snapshot.radio_tx is RadioTx.OFF,
            total=5,
            step=0.01,
            description="the delayed pre-key OFF reply to land",
        )
        assert radio.tx_snapshot.lease_id is not None
        link.finish_on.set()
        await _drive_task(
            virtual_clock,
            released,
            total=5,
            step=0.01,
            description="release after delayed pre-key OFF reply",
        )
        await released
        await _drive_task(
            virtual_clock,
            keyed,
            total=5,
            step=0.01,
            description="the key write and its owed OFF to settle",
        )
        await keyed
        await _drive_task(
            virtual_clock,
            prekey,
            total=5,
            step=0.01,
            description="the pre-key read to settle its OFF readback",
        )
        await prekey
        assert link.ptt_writes == [True, False]
    finally:
        link.finish_on.set()
        tasks = [task for task in (keyed, released, prekey) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
