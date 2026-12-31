"""Observation adapter coverage for the external rigctld client backend."""
# mypy: disable-error-code=untyped-decorator

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer, FakeRigctldState
from rigplane._poller_types import (
    CommandQueue,
    EnableScope,
    PttOn,
    SetAfLevel,
    SetAttenuator,
    SetFreq,
    SetMode,
    SetNB,
    SetNR,
    SetPreamp,
    SetRfGain,
)
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.backends.rigctld_client.radio import RigctldClientObservationPoller
from rigplane.backends.rigctld_client.observations import (
    RigctldClientObservationAdapter,
    build_external_rigctld_acquisition_profile,
    resolve_external_rigctld_poll_intervals,
)
from rigplane.backends.rigctld_client.transport import (
    RigctldCommandError,
    RigctldControlSupport,
    RigctldLevelSupport,
)
from rigplane.core.exceptions import TimeoutError as RadioTimeoutError
from rigplane.startup_abort import StartupAbortReason, StartupAborted
from rigplane.core.acquisition_scheduler import AcquisitionScheduler, AcquisitionStatus
from rigplane.core.capabilities import CAP_POWER_CONTROL, CAP_TX
from rigplane.core.radio_protocol import (
    PhysicalWriteReadbackCapable,
    PowerControlCapable,
)
from rigplane.core.state_acquisition_policy import FieldAvailability
from rigplane.core.command_service import (
    CommandExecutionResult,
    CommandService,
    command_intent_from_request,
)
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
from rigplane.exceptions import CommandError
from rigplane.testing.timing import ManualClock, VirtualClock, await_until


_MEDIUM_INTERVAL, _SLOW_INTERVAL = resolve_external_rigctld_poll_intervals(
    build_external_rigctld_acquisition_profile(vfo_supported=True)
)


def _clock() -> float:
    return 50.0


@pytest.mark.parametrize(
    "host,expected", [("localhost", "localhost:4532"), ("::1", "[::1]:4532")]
)
def test_rigctld_startup_banner_shows_endpoint(host, expected, capsys):
    from rigplane.cli import _print_startup_banner

    radio = RigctldClientRadio(host=host, port=4532)
    _print_startup_banner(radio=radio)
    assert f"External rigctld at {expected}" in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.realtime(reason="real web listener and production rigctld acquisition")
async def test_cli_web_startup_banner_shows_external_rigctld_endpoint(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from rigplane.cli import main

    monkeypatch.setenv("ICOM_DEBUG", "0")
    monkeypatch.setenv("ICOM_LOG_FILE", "off")
    monkeypatch.delenv("ICOM_PID_FILE", raising=False)

    def exit_as_exception(code: int) -> None:
        raise SystemExit(code)

    def stop_after_start(loop, on_signal):
        loop.call_soon(on_signal)

    def invoke_main(argv: list[str]) -> int:
        with (
            patch("sys.argv", argv),
            patch("rigplane.cli.signal.signal", autospec=True),
            patch("rigplane.cli.logging.basicConfig", autospec=True),
            patch("rigplane.cli.os._exit", side_effect=exit_as_exception),
            patch(
                "rigplane.web.server._install_shutdown_signal_handlers",
                stop_after_start,
            ),
        ):
            try:
                main()
            except SystemExit as exc:
                return int(exc.code)
        raise AssertionError("main() did not exit")

    async with FakeRigctldServer() as server:
        host, port = server.host, server.port
        argv = [
            "rigplane",
            "--backend",
            "rigctld",
            "--host",
            host,
            "--control-port",
            str(port),
            "web",
            "--listen",
            "127.0.0.1",
            "--port",
            "0",
            "--no-rigctld",
            "--no-discovery",
        ]
        assert await asyncio.to_thread(invoke_main, argv) == 0
        assert (
            f"  Radio:    External rigctld at {host}:{port}" in capsys.readouterr().out
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["FT-891", "FT-450D", "IC-7300"])
async def test_optional_rigctld_refusals_preserve_frequency_and_diagnostics(
    model: str, caplog: pytest.LogCaptureFixture
) -> None:
    behavior = FakeRigctldBehavior(
        malformed_responses={"l RF": b"RPRT -9\n", "l AF": b"RPRT -9\n"}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model=model)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            first = await adapter.read_freq_mode_controls()
            second = await adapter.read_freq_mode_controls()
            for batch in (first, second):
                assert [observation.value for observation in batch] == [
                    14_074_000,
                    "USB",
                    2400,
                ]
            assert server.commands_seen.count("l RF") == 1
            assert server.commands_seen.count("l AF") == 1
            scheduler = getattr(radio, "_acquisition_scheduler")
            diagnostics = scheduler.diagnostics()["readRefusals"]
            for name, command in (("rf_gain", "l RF"), ("af_level", "l AF")):
                entry = diagnostics[f"receiver.main.operator_controls.{name}"]
                assert entry["status"] == "unavailable"
                assert entry["command"] == command
                assert entry["frame"] == "RPRT -9"
                assert "RPRT -9" in entry["detail"]
                assert sum(command in record.message for record in caplog.records) == 1
            slow = await adapter.read_slow_controls()
            assert {item.path.name for item in slow} == {"preamp", "att", "nb", "nr"}
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_optional_rigctld_controls_remain_available_when_supported() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model="Dummy")
        await radio.connect()
        try:
            observations = await RigctldClientObservationAdapter(
                radio, clock=_clock
            ).read_freq_mode_controls()
            assert [item.value for item in observations] == [
                14_074_000,
                "USB",
                2400,
                pytest.approx(128 / 255),
                pytest.approx(76 / 255),
            ]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_poller_publishes_frequency_and_mode_with_refused_levels() -> None:
    behavior = FakeRigctldBehavior(
        malformed_responses={"l RF": b"RPRT -9\n", "l AF": b"RPRT -9\n"}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            published = []
            poller = radio.create_observation_poller(callback=published.extend)
            await poller._poll_medium()
            values = {item.path.name: item.value for item in published}
            assert values["freq_hz"] == 14_074_000
            assert values["mode"] == "USB"
            assert values["filter_width"] == 2400
            assert "rf_gain" not in values
            assert "af_level" not in values
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_slow_refusals_are_isolated_and_retried_after_backoff() -> None:
    now = [50.0]
    behavior = FakeRigctldBehavior(
        malformed_responses={"l PREAMP": b"RPRT -9\n", "u NB": b"RPRT -9\n"}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=lambda: now[0])
            first = await adapter.read_slow_controls()
            assert {item.path.name for item in first} == {
                "rf_gain",
                "af_level",
                "att",
                "nr",
            }
            await adapter.read_slow_controls()
            assert server.commands_seen.count("l PREAMP") == 1
            assert server.commands_seen.count("u NB") == 1
            behavior.malformed_responses.clear()
            now[0] += 1000
            recovered = await adapter.read_slow_controls()
            assert {item.path.name for item in recovered} == {
                "rf_gain",
                "af_level",
                "preamp",
                "att",
                "nb",
                "nr",
            }
            scheduler = getattr(radio, "_acquisition_scheduler")
            assert scheduler.diagnostics()["readRefusals"] == {}
        finally:
            await radio.disconnect()


class _NoopCommandExecutor:
    async def execute(self, intent: object) -> CommandExecutionResult:
        del intent
        return CommandExecutionResult(details={"queued": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["cancel", "replace", "error", "readback"])
async def test_rigctld_drain_claims_live_pending_finite_turn(mode, monkeypatch):
    from test_command_queue_execution import assert_live_pending_turn

    queue = CommandQueue()
    radio = RigctldClientRadio(host="127.0.0.1", port=4532)
    poller = RigctldClientObservationPoller(
        radio, lambda _: None, medium_interval=1, slow_interval=1, command_queue=queue
    )

    def install_readback(note):
        original = poller._track_readback_entry

        def track(command, correlation):
            original(command, correlation)
            if command == SetFreq(1):
                note()

        monkeypatch.setattr(poller, "_track_readback_entry", track)

    await assert_live_pending_turn(
        queue,
        poller._drain_commands,
        lambda leaf: monkeypatch.setattr(poller, "_execute_command", leaf),
        mode=mode,
        install_readback=install_readback,
    )


@pytest.mark.asyncio
async def test_get_reads_emit_hamlib_observations() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)

            observations = await adapter.read_freq_mode_controls()

            assert [str(item.path) for item in observations] == [
                "receiver.main.active.freq_mode.freq_hz",
                "receiver.main.active.freq_mode.mode",
                "receiver.main.active.freq_mode.filter_width",
                "receiver.main.operator_controls.rf_gain",
                "receiver.main.operator_controls.af_level",
            ]
            assert [item.value for item in observations] == [
                14_074_000,
                "USB",
                2400,
                pytest.approx(128 / 255),
                pytest.approx(76 / 255),
            ]
            assert all(item.source.source == "hamlib_response" for item in observations)
            assert all(
                item.source.provider == "external_rigctld" for item in observations
            )
            assert all(item.source.transport == "rigctld" for item in observations)
            assert all(item.timestamp_monotonic == 50.0 for item in observations)
            assert observations[0].max_age == 8.0
            assert observations[-1].max_age == 120.0
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_observation_poller_drains_web_commands_before_readback() -> None:
    # MOR-6232: the queued SetPreamp(2) needs the daemon's two-value list.
    state = FakeRigctldState(dump_state_model_id=1)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            loop = asyncio.get_running_loop()
            futures = []
            for command in (
                SetFreq(7_050_000),
                SetMode("LSB", filter_width=1800),
                PttOn(),
                SetRfGain(200),
                SetAfLevel(51),
                SetPreamp(2),
                SetAttenuator(18),
                SetNB(True),
                SetNR(True),
            ):
                future: asyncio.Future[None] = loop.create_future()
                futures.append(future)
                queue.put_ordered(future=future, cmd=command)

            observations = []
            clock = ManualClock()
            poller = RigctldClientObservationPoller(
                radio,
                callback=observations.extend,
                command_queue=queue,
                clock=clock,
                medium_interval=_MEDIUM_INTERVAL,
                slow_interval=_SLOW_INTERVAL,
            )

            await poller._poll_medium()  # noqa: SLF001
            await poller._poll_slow()  # noqa: SLF001

            assert all(future.done() and not future.cancelled() for future in futures)
            assert all(future.result() is None for future in futures)
            # The freq/mode batch leads the cycle. TX meters follow the PTT read.
            assert [str(item.path) for item in observations] == [
                "receiver.main.active.freq_mode.freq_hz",
                "receiver.main.active.freq_mode.mode",
                "receiver.main.active.freq_mode.filter_width",
                "receiver.main.operator_controls.rf_gain",
                "receiver.main.operator_controls.af_level",
                "global.tx_state.observed_ptt",
                "global.tx_state.ptt",
                "global.meters.power",
                "global.meters.swr",
                "receiver.main.vfo.active_slot",
                "receiver.main.operator_controls.preamp",
                "receiver.main.operator_controls.att",
                "receiver.main.operator_toggles.nb",
                "receiver.main.operator_toggles.nr",
                "receiver.main.operator_controls.rf_gain",
                "receiver.main.operator_controls.af_level",
                "receiver.main.operator_controls.preamp",
                "receiver.main.operator_controls.att",
                "receiver.main.operator_toggles.nb",
                "receiver.main.operator_toggles.nr",
            ]
            assert [item.value for item in observations] == [
                7_050_000,
                "LSB",
                1800,
                pytest.approx(200 / 255),
                pytest.approx(51 / 255),
                ObservedPtt.ON,
                True,
                128,
                1.2,
                "A",
                2,
                18,
                True,
                True,
                pytest.approx(200 / 255),
                pytest.approx(51 / 255),
                2,
                18,
                True,
                True,
            ]
            assert all(item.source.source == "hamlib_response" for item in observations)
            assert observations[0].correlation_id is None
            observations.clear()
            clock.advance(1.0)
            await poller._poll_medium()  # noqa: SLF001
            assert str(observations[0].path) == "receiver.main.active.freq_mode.freq_hz"
            assert observations[0].value == 7_050_000
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_critical_refusal_after_timeouts_is_terminal_with_wire_evidence() -> None:
    from rigplane.web.web_startup import _abort_on_startup_defect

    radio = RigctldClientRadio(host="127.0.0.1", port=4532)
    adapter = RigctldClientObservationAdapter(radio, clock=lambda: 20.0)
    scheduler = AcquisitionScheduler(profile=adapter.profile)
    radio._acquisition_scheduler = scheduler
    scheduler.begin_startup_read_retry(initial_budget=3, initial=0)
    path = FieldPath.active("main", "freq_mode", "freq_hz")
    read = AsyncMock(side_effect=RadioTimeoutError("no answer"))
    for _ in range(3):
        with pytest.raises(RadioTimeoutError):
            await adapter._read_critical("freq", read, path, command="f")
    assert scheduler.startup_defect is None
    assert not scheduler.startup_read_retry_exhausted(
        path, attempts=3, initial_budget=3, now=20.0
    )
    read.side_effect = RigctldCommandError("f", -9)
    with pytest.raises(RigctldCommandError):
        await adapter._read_critical("freq", read, path, command="f")
    defect = scheduler.startup_defect
    assert defect is not None
    assert defect.reason_code is StartupAbortReason.DECLARED_READ_REFUSED
    assert defect.command == "f"
    assert defect.frame == "RPRT -9"
    read.side_effect = None
    read.return_value = 14_074_000
    await adapter._read_critical("freq", read, path, command="f")
    with pytest.raises(StartupAborted) as caught:
        _abort_on_startup_defect(scheduler, elapsed_seconds=1.0)
    assert scheduler.startup_defect is defect
    assert caught.value.critical_read.command == "f"
    assert caught.value.critical_read.outcome == "refused"


@pytest.mark.asyncio
async def test_refused_ptt_cycle_completes_with_write_reconciled() -> None:
    """MOR-4456: a refused `t` stays in-cycle across consecutive reads.

    Three medium cycles against a rigctld that refuses `t`: no raise, no
    reconnect (the transport stays connected), `t` is asked once per cycle,
    PTT publishes unknown each cycle without the raw PTT path, the VFO
    still arrives, and a queued control write is still reconciled.
    """
    # MOR-6232: the queued SetPreamp(2) needs the daemon's two-value list.
    state = FakeRigctldState(dump_state_model_id=1)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            server.behavior.unsupported_commands.add("t")
            queue = CommandQueue()
            loop = asyncio.get_running_loop()
            future: asyncio.Future[None] = loop.create_future()
            queue.put_ordered(future=future, cmd=SetPreamp(2))
            observations = []
            poller = radio.create_observation_poller(
                callback=observations.extend,
                command_queue=queue,
            )
            for _ in range(3):
                await poller._poll_medium()  # noqa: SLF001
            assert future.done() and future.result() is None
            assert server.commands_seen.count("t") == 3
            assert radio._transport.connected  # noqa: SLF001
            assert radio._critical_read_timeouts == {}  # noqa: SLF001
            by_path = [str(item.path) for item in observations]
            assert "global.tx_state.ptt" not in by_path
            assert by_path.count("global.tx_state.observed_ptt") == 3
            assert [
                item.value
                for item in observations
                if str(item.path).endswith("observed_ptt")
            ] == [ObservedPtt.UNKNOWN] * 3
            assert by_path.count("receiver.main.vfo.active_slot") == 3
            # The queued write drains on the first cycle and its readback
            # reconciles there; later cycles have an empty queue.
            assert [
                item.value for item in observations if str(item.path).endswith("preamp")
            ] == [2]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", (False, True))
async def test_newer_physical_dispatch_supersedes_older_readback(
    terminal: bool,
) -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            store = StateStore()
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=store,
            )
            intent = command_intent_from_request(
                "set_freq",
                {"freq": 7_050_000, "receiver": 0},
                source="websocket",
                command_id="ws-rigctld-set-freq",
            )
            await service.execute(intent)
            assert service.pending_overlays(
                source="websocket",
                session_id=None,
                command_id="ws-rigctld-set-freq",
            )

            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            queue.put_ordered(
                SetFreq(7_050_000),
                future=future,
                command_id="ws-rigctld-set-freq",
                source="websocket",
                command_service=service,
            )
            observations = []
            clock = ManualClock()
            poller = RigctldClientObservationPoller(
                radio,
                callback=observations.extend,
                command_queue=queue,
                clock=clock,
                medium_interval=_MEDIUM_INTERVAL,
                slow_interval=_SLOW_INTERVAL,
            )
            results = []
            radio.set_physical_write_result_callback(results.append)

            await poller._drain_commands()  # noqa: SLF001

            assert future.done()
            assert future.result() is None
            with pytest.raises(KeyError):
                store.snapshot().field("receiver.0.freq_mode.freq_hz")

            if terminal:
                service.fail_command(
                    "ws-rigctld-set-freq", source="websocket", session_id=None
                )
            queue.put_ordered(
                SetFreq(7_050_000),
                command_id="ws-rigctld-set-freq" if terminal else None,
                source="websocket",
                command_service=service,
            )
            await poller._drain_commands()  # noqa: SLF001
            assert poller._pending_readback_entries == []  # noqa: SLF001
            assert results[-1].status == "superseded"

            clock.advance(1.0)
            await poller._poll_medium()  # noqa: SLF001
            for observation in observations:
                service.apply_observation(observation)

            freq_observation = next(
                item
                for item in observations
                if str(item.path) == "receiver.main.active.freq_mode.freq_hz"
            )
            assert not any(
                event.state == "reconciled" for event in service.lifecycle_events()
            )
            assert (
                store.snapshot().field("receiver.main.active.freq_mode.freq_hz").value
                == 7_050_000
            )
            assert freq_observation.source.source == "hamlib_response"
            assert freq_observation.source.command_source is None
            assert freq_observation.source.session_id is None
            assert freq_observation.correlation_id is None
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_observation_poller_does_not_reconcile_nonmatching_readback() -> None:
    state = FakeRigctldState(
        frequency_hz=7_050_000, silently_refused_hz=frozenset({7_060_000})
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            store = StateStore()
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=store,
            )
            intent = command_intent_from_request(
                "set_freq",
                {"freq": 7_060_000, "receiver": 0},
                source="websocket",
                command_id="ws-rigctld-mismatch",
            )
            await service.execute(intent)
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            queue.put_ordered(
                SetFreq(7_060_000),
                future=future,
                command_id="ws-rigctld-mismatch",
                source="websocket",
                command_service=service,
            )
            observations = []
            results = []
            radio.set_physical_write_result_callback(results.append)
            poller = radio.create_observation_poller(
                callback=observations.extend,
                command_queue=queue,
            )

            await poller._poll_medium()  # noqa: SLF001
            for observation in observations:
                service.apply_observation(observation)

            assert service.pending_overlays(
                source="websocket",
                session_id=None,
                command_id="ws-rigctld-mismatch",
            )
            assert [
                event.state
                for event in service.lifecycle_events()
                if event.command_id == "ws-rigctld-mismatch"
            ] == ["accepted", "queued", "sent", "acknowledged"]
            freq_observation = next(
                item
                for item in observations
                if str(item.path) == "receiver.main.active.freq_mode.freq_hz"
            )
            assert freq_observation.value == 7_050_000
            assert freq_observation.correlation_id is None
            result = results.pop()
            assert result.status == "mismatched"
            assert (
                store.snapshot().field("receiver.main.active.freq_mode.freq_hz").value
                == 7_050_000
            )
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_observation_poller_discards_nonmatching_readback_expectation() -> None:
    state = FakeRigctldState(
        frequency_hz=7_050_000, silently_refused_hz=frozenset({7_060_000})
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            clock = FreshnessClock(start=61.0)
            store = StateStore(freshness_clock=clock)
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=store,
                clock=clock.now,
            )
            command_id = "ws-rigctld-stale-mismatch"
            intent = command_intent_from_request(
                "set_freq",
                {"freq": 7_060_000, "receiver": 0},
                source="websocket",
                command_id=command_id,
            )
            await service.execute(intent)
            queue.put_ordered(
                SetFreq(7_060_000),
                command_id=command_id,
                source="websocket",
                command_service=service,
            )
            observations = []
            poller = RigctldClientObservationPoller(
                radio,
                callback=observations.extend,
                command_queue=queue,
                clock=lambda: clock.advance(0.001),
                medium_interval=_MEDIUM_INTERVAL,
                slow_interval=_SLOW_INTERVAL,
            )

            await poller._poll_medium()  # noqa: SLF001
            for observation in observations:
                service.apply_observation(observation)

            assert (
                service.readback_expectations(
                    source="websocket",
                    session_id=None,
                    command_id=command_id,
                )
                == ()
            )
            clock.advance(2.01)
            assert (
                service.pending_overlays(
                    source="websocket",
                    session_id=None,
                    command_id=command_id,
                )
                == ()
            )
            stale_matching_observation = next(
                item
                for item in observations
                if str(item.path) == "receiver.main.active.freq_mode.freq_hz"
            )
            service.apply_observation(
                Observation(
                    path=stale_matching_observation.path,
                    value=7_060_000,
                    source=SourceMetadata(
                        source="hamlib_response",
                        provider="external_rigctld",
                        transport="rigctld",
                        command_source="websocket",
                        session_id=None,
                    ),
                    timestamp_monotonic=clock.now(),
                    correlation_id=command_id,
                )
            )

            assert [
                event.state
                for event in service.lifecycle_events()
                if event.command_id == command_id
            ] == ["accepted", "queued", "sent", "acknowledged"]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", (False, True))
async def test_observation_poller_discards_expectation_when_readback_unavailable(
    cancel: bool,
) -> None:
    # MOR-6232: the ``set_preamp`` level-2 intent needs the daemon's list.
    state = FakeRigctldState(dump_state_model_id=1)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            clock = FreshnessClock(start=70.0)
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=StateStore(freshness_clock=clock),
                clock=clock.now,
            )
            command_id = "ws-rigctld-no-readback"
            intent = command_intent_from_request(
                "set_preamp",
                {"level": 2, "receiver": 0},
                source="websocket",
                command_id=command_id,
            )
            await service.execute(intent)
            queue.put_ordered(
                SetPreamp(2),
                command_id=command_id,
                source="websocket",
                command_service=service,
            )
            results = []
            radio.set_physical_write_result_callback(results.append)
            poller = RigctldClientObservationPoller(
                radio,
                callback=lambda _observations: None,
                command_queue=queue,
                clock=clock.now,
                medium_interval=_MEDIUM_INTERVAL,
                slow_interval=_SLOW_INTERVAL,
            )

            await poller._drain_commands()  # noqa: SLF001
            poller._annotate_readback_observations(())  # noqa: SLF001
            assert not results and poller._pending_readback_entries  # noqa: SLF001
            if cancel:
                await poller.stop()
            else:
                clock.advance(20.0)
                poller._annotate_readback_observations(())  # noqa: SLF001

            assert (
                service.readback_expectations(
                    source="websocket",
                    session_id=None,
                    command_id=command_id,
                )
                == ()
            )
            assert results.pop().status == ("cancelled" if cancel else "timed_out")
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_name", "params", "queue_command", "path_text", "expected_value"),
    (
        (
            "set_rf_gain",
            {"level": 200, "receiver": 0},
            SetRfGain(200),
            "receiver.main.operator_controls.rf_gain",
            pytest.approx(200 / 255),
        ),
        (
            "set_af_level",
            {"level": 51, "receiver": 0},
            SetAfLevel(51),
            "receiver.main.operator_controls.af_level",
            pytest.approx(51 / 255),
        ),
        (
            "set_preamp",
            {"level": 2, "receiver": 0},
            SetPreamp(2),
            "receiver.main.operator_controls.preamp",
            2,
        ),
        (
            "set_attenuator",
            {"db": 18, "receiver": 0},
            SetAttenuator(18),
            "receiver.main.operator_controls.att",
            18,
        ),
        (
            "set_nb",
            {"on": True, "receiver": 0},
            SetNB(True),
            "receiver.main.operator_toggles.nb",
            True,
        ),
        (
            "set_nr",
            {"on": True, "receiver": 0},
            SetNR(True),
            "receiver.main.operator_toggles.nr",
            True,
        ),
        (
            "set_mode",
            {"mode": "USB"},
            SetMode("USB"),
            "receiver.main.active.freq_mode.mode",
            "USB",
        ),
    ),
)
async def test_observation_poller_reconciles_slow_control_set_without_waiting_for_slow_poll(
    command_name: str,
    params: dict[str, object],
    queue_command: object,
    path_text: str,
    expected_value: object,
) -> None:
    # MOR-6232: the ``set_preamp`` parameter needs the daemon's two-value list.
    state = FakeRigctldState(dump_state_model_id=1)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            store = StateStore()
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=store,
            )
            command_id = f"ws-rigctld-{command_name}"
            intent = command_intent_from_request(
                command_name,
                params,
                source="websocket",
                command_id=command_id,
            )
            await service.execute(intent)
            assert service.pending_overlays(
                source="websocket",
                session_id=None,
                command_id=command_id,
            )
            queue.put_ordered(
                queue_command,
                command_id=command_id,
                source="websocket",
                command_service=service,
            )
            observations = []
            results = []
            poller = radio.create_observation_poller(
                callback=observations.extend,
                command_queue=queue,
            )

            def collect_reentrantly(result) -> None:  # type: ignore[no-untyped-def]
                results.append(result)
                if len(results) == 1:
                    poller._finish_readbacks(  # noqa: SLF001
                        poller._pending_readback_entries,
                        result.status,  # noqa: SLF001
                    )

            radio.set_physical_write_result_callback(collect_reentrantly)

            await poller._poll_medium()  # noqa: SLF001
            for observation in observations:
                service.apply_observation(observation)

            assert (
                service.pending_overlays(
                    source="websocket",
                    session_id=None,
                    command_id=command_id,
                )
                == ()
            )
            assert [
                event.state
                for event in service.lifecycle_events()
                if event.command_id == command_id
            ] == ["accepted", "queued", "sent", "acknowledged", "reconciled"]
            readback = next(
                item for item in observations if str(item.path) == path_text
            )
            assert readback.value == expected_value
            assert readback.source.source == "hamlib_response"
            assert readback.correlation_id == command_id
            assert [result.status for result in results] == ["reconciled"]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_observation_poller_correlates_slow_control_after_overlay_ttl_edge() -> (
    None
):
    # MOR-6232: the level-2 intent needs the daemon's two-value list.
    state = FakeRigctldState(dump_state_model_id=1)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            clock = FreshnessClock(start=70.0)
            store = StateStore(freshness_clock=clock)
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=store,
                clock=clock.now,
            )
            command_id = "ws-rigctld-preamp-ttl-edge"
            intent = command_intent_from_request(
                "set_preamp",
                {"level": 2, "receiver": 0},
                source="websocket",
                command_id=command_id,
            )
            await service.execute(intent)
            clock.advance(2.01)
            assert (
                service.pending_overlays(
                    source="websocket",
                    session_id=None,
                    command_id=command_id,
                )
                == ()
            )
            queue.put_ordered(
                SetPreamp(2),
                command_id=command_id,
                source="websocket",
                command_service=service,
            )
            observations = []
            poller = RigctldClientObservationPoller(
                radio,
                callback=observations.extend,
                command_queue=queue,
                clock=lambda: clock.advance(0.01),
                medium_interval=_MEDIUM_INTERVAL,
                slow_interval=_SLOW_INTERVAL,
            )

            await poller._poll_medium()  # noqa: SLF001
            for observation in observations:
                service.apply_observation(observation)

            readback = next(
                item
                for item in observations
                if str(item.path) == "receiver.main.operator_controls.preamp"
            )
            assert readback.source.source == "hamlib_response"
            assert readback.source.command_source == "websocket"
            assert readback.source.session_id is None
            assert readback.correlation_id == command_id
            assert [
                event.state
                for event in service.lifecycle_events()
                if event.command_id == command_id
            ] == ["accepted", "queued", "sent", "acknowledged", "reconciled"]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_observation_poller_reconciles_only_matching_source_session() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            clock = ManualClock()
            service = CommandService(
                executor=_NoopCommandExecutor(),
                state_store=StateStore(),
                clock=clock,
            )
            websocket_intent = command_intent_from_request(
                "set_freq",
                {"freq": 7_050_000, "receiver": 0},
                source="websocket",
                command_id="shared-rigctld-set",
                session_id="ws-a",
            )
            http_intent = command_intent_from_request(
                "set_freq",
                {"freq": 7_050_000, "receiver": 0},
                source="http",
                command_id="shared-rigctld-set",
            )
            await service.execute(websocket_intent)
            await service.execute(http_intent)
            queue.put_ordered(
                SetFreq(7_050_000),
                command_id="shared-rigctld-set",
                source="http",
                command_service=service,
            )
            observations = []
            poller = RigctldClientObservationPoller(
                radio,
                callback=observations.extend,
                command_queue=queue,
                clock=clock,
                medium_interval=_MEDIUM_INTERVAL,
                slow_interval=_SLOW_INTERVAL,
            )

            await poller._drain_commands()  # noqa: SLF001
            clock.advance(1.0)
            await poller._poll_medium()  # noqa: SLF001
            for observation in observations:
                service.apply_observation(observation)

            assert service.pending_overlays(source="http", session_id=None) == ()
            assert service.pending_overlays(
                source="websocket",
                session_id="ws-a",
                command_id="shared-rigctld-set",
            )
            reconciled = [
                event
                for event in service.lifecycle_events()
                if event.state == "reconciled"
            ]
            assert [
                (event.source, event.details.get("session_id")) for event in reconciled
            ] == [
                ("http", None),
            ]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_observation_poller_unsupported_command_fails_future() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            queue = CommandQueue()
            future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            queue.put_ordered(EnableScope(), future=future)
            poller = radio.create_observation_poller(
                callback=lambda _observations: None,
                command_queue=queue,
            )

            await poller._drain_commands()  # noqa: SLF001

            assert future.done()
            with pytest.raises(CommandError, match="not supported"):
                future.result()

            service = CommandService(
                executor=_NoopCommandExecutor(), state_store=StateStore()
            )
            make_intent = command_intent_from_request
            await service.execute(
                make_intent("set_freq", {"freq": 1}, source="http", command_id="r")
            )
            put = queue.put_ordered
            put(SetFreq(1), command_id="r", source="http", command_service=service)
            results = []
            radio.set_physical_write_result_callback(
                lambda result: (results.append(result), 1 / 0)
            )
            poller._execute_command = AsyncMock(  # type: ignore[method-assign]  # noqa: SLF001
                side_effect=CommandError("RPRT -1")
            )
            await poller._drain_commands()  # noqa: SLF001
            assert results.pop().status == "rejected"
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_radio_observation_poller_emits_adapter_covered_reads() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            observations = []
            poller = radio.create_observation_poller(callback=observations.extend)

            await poller._poll_medium()  # noqa: SLF001

            # MOR-4456: the answered freq/mode batch is published before
            # `t` is asked (a silent `t` must not starve it), so it leads
            # the cycle and the ptt readback follows it. MOR-6177: the
            # daemon lists STRENGTH, so the S-meter read rides the medium
            # tier behind the transmit-state read, ahead of the VFO.
            assert [str(item.path) for item in observations] == [
                "receiver.main.active.freq_mode.freq_hz",
                "receiver.main.active.freq_mode.mode",
                "receiver.main.active.freq_mode.filter_width",
                "receiver.main.operator_controls.rf_gain",
                "receiver.main.operator_controls.af_level",
                "global.tx_state.observed_ptt",
                "global.tx_state.ptt",
                "receiver.main.meters.s_meter",
                "receiver.main.vfo.active_slot",
            ]
            assert [item.value for item in observations] == [
                14_074_000,
                "USB",
                2400,
                pytest.approx(128 / 255),
                pytest.approx(76 / 255),
                ObservedPtt.OFF,
                False,
                -40,
                "A",
            ]
            assert all(item.source.source == "hamlib_response" for item in observations)
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", (False, True))
async def test_stale_external_rigctld_poll_clears_correlation_at_generation_boundary(
    slow: bool,
) -> None:
    # MOR-6232: the slow ``SetPreamp(2)`` needs the daemon's two-value list.
    state = FakeRigctldState(dump_state_model_id=1)
    async with FakeRigctldServer(state=state) as server:
        async with RigctldClientRadio(host=server.host, port=server.port) as radio:
            store = StateStore()
            queue = CommandQueue()
            service = CommandService(executor=_NoopCommandExecutor(), state_store=store)
            command = SetPreamp(2) if slow else SetFreq(7_050_000)
            intent = command_intent_from_request(
                "set_preamp" if slow else "set_freq",
                {"level": 2} if slow else {"freq": 7_050_000},
                source="websocket",
                command_id="g2",
            )
            await service.execute(intent)
            queue.put_ordered(
                command,
                command_id="g2",
                source="websocket",
                command_service=service,
            )
            poller = radio.create_observation_poller(
                callback=lambda batch: list(map(service.apply_observation, batch)),
                command_queue=queue,
            )
            results = []
            radio.set_physical_write_result_callback(results.append)
            poller.bind_provider_generation(
                capture=lambda: store.provider_generation,
                advance=store.begin_provider_generation,
            )
            method = "read_slow_controls" if slow else "read_freq_mode_controls"
            original = getattr(RigctldClientObservationAdapter, method)
            started = asyncio.Event()
            release = asyncio.Event()

            async def delayed(
                self: RigctldClientObservationAdapter,
            ) -> tuple[Observation, ...]:
                started.set()
                await release.wait()
                return await original(self)

            with pytest.MonkeyPatch.context() as patch:
                if slow:
                    await poller._drain_commands()  # noqa: SLF001
                patch.setattr(RigctldClientObservationAdapter, method, delayed)
                poll = poller._poll_slow if slow else poller._poll_medium  # noqa: SLF001
                task = asyncio.create_task(poll())
                await started.wait()
                assert len(poller._pending_readback_entries) == 1  # noqa: SLF001
                await radio.disconnect()
                assert poller._pending_readback_entries == []  # noqa: SLF001
                assert results.pop().status == "provider_lost"
                assert not service.readback_expectations(
                    command_id="g2", source="websocket", session_id=None
                )
                await radio.connect()
                release.set()
                await task

            assert poller._pending_readback_entries == []  # noqa: SLF001
            assert not service.readback_expectations(
                command_id="g2", source="websocket", session_id=None
            )
            assert service.pending_overlays(
                source="websocket", command_id="g2", session_id=None
            )
            await poll()
            assert poller._pending_readback_entries == []  # noqa: SLF001
            assert not any(
                event.state == "reconciled" for event in service.lifecycle_events()
            )
            await radio.disconnect()
            await radio.connect()
            assert store.provider_generation == 2


def test_command_response_observations_use_external_rigctld_provider() -> None:
    adapter = RigctldClientObservationAdapter(None, clock=_clock)
    intent = command_intent_from_request(
        "set_freq",
        {"freq": 7_050_000},
        source="rigctld",
        command_id="rig-set-1",
        session_id="client-1",
    )

    observation = adapter.command_response(intent)

    assert str(observation.path) == "receiver.main.active.freq_mode.freq_hz"
    assert observation.value == 7_050_000
    assert observation.source.source == "command_response"
    assert observation.source.provider == "external_rigctld"
    assert observation.source.transport == "rigctld"
    assert observation.source.command_source == "rigctld"
    assert observation.source.session_id == "client-1"
    assert observation.correlation_id == "rig-set-1"


def test_command_response_normalizes_receiver_zero_control_paths() -> None:
    adapter = RigctldClientObservationAdapter(None, clock=_clock)
    intent = command_intent_from_request(
        "set_preamp",
        {"level": 2, "receiver": 0},
        source="rigctld",
        command_id="rig-preamp-1",
    )

    observation = adapter.command_response(intent)

    assert str(observation.path) == "receiver.main.operator_controls.preamp"
    assert observation.value == 2
    assert observation.max_age == 120.0


def test_capability_gaps_are_explicit_for_external_rigctld_profile() -> None:
    profile = build_external_rigctld_acquisition_profile(vfo_supported=False)
    power = FieldPath.global_("tx_state", "power_on")
    active_slot = FieldPath.active_slot("main")
    scheduler = AcquisitionScheduler(profile=profile)

    power_result = scheduler.ensure_fresh(
        power,
        max_age=1.0,
        priority="user",
        reason="startup",
    )
    vfo_result = scheduler.ensure_fresh(
        active_slot,
        max_age=1.0,
        priority="user",
        reason="vfo-get",
    )

    assert power_result.status is AcquisitionStatus.UNAVAILABLE
    assert "power state" in power_result.message
    assert vfo_result.status is AcquisitionStatus.UNAVAILABLE
    assert "VFO slot" in vfo_result.message


@pytest.mark.parametrize("vfo_supported", (True, False))
@pytest.mark.parametrize(
    "control_support",
    (
        None,
        # A statement that lists none of the six gated controls.
        RigctldControlSupport(
            preamp=False,
            attenuator=False,
            rf_gain=False,
            af_level=False,
            nb=False,
            nr=False,
        ),
    ),
    ids=("no-statement", "lists-nothing"),
)
@pytest.mark.parametrize(
    "level_support",
    (
        None,
        # A statement that lists none of the meter/power levels.
        RigctldLevelSupport(
            strength=False,
            power_meter=False,
            swr=False,
            rfpower_get=False,
            rfpower_set=False,
        ),
        # A statement that lists every level, both RFPOWER directions.
        RigctldLevelSupport(
            strength=True,
            power_meter=True,
            swr=True,
            rfpower_get=True,
            rfpower_set=True,
        ),
    ),
    ids=("no-statement", "lists-nothing", "lists-everything"),
)
def test_unsupported_capabilities_are_never_required_at_startup(
    vfo_supported: bool,
    control_support: RigctldControlSupport | None,
    level_support: RigctldLevelSupport | None,
) -> None:
    """MOR-181/MOR-6177: startup never waits for what the daemon does not list.

    A control or level without the daemon's statement can never be
    observed, so it must not hold the startup gate -- including when no
    block parsed at all (``None``), the MOR-6177 regression where the
    meter/power policies sat in ``field_policies`` unconditionally.
    """
    profile = build_external_rigctld_acquisition_profile(
        vfo_supported=vfo_supported,
        control_support=control_support,
        level_support=level_support,
    )
    scheduler = AcquisitionScheduler(profile=profile)

    pending = scheduler.unobserved_startup_paths(())

    # Not vacuous: the profile always leaves pollable paths outstanding.
    assert pending
    assert all(profile.capability_for(path).can_poll for path in pending)
    # The level paths join the startup set exactly when the daemon listed
    # them (the TX meters never join: their policies are ``tx_only``).
    s_meter = FieldPath.receiver("main", "meters", "s_meter")
    power_meter = FieldPath.global_("meters", "power")
    swr_meter = FieldPath.global_("meters", "swr")
    power_level = FieldPath.global_("operator_controls", "power_level")
    listed = level_support is not None
    assert (s_meter in pending) is bool(listed and level_support.strength)
    assert (power_level in pending) is bool(
        listed and level_support.rfpower_get and level_support.rfpower_set
    )
    assert power_meter not in pending
    assert swr_meter not in pending


@pytest.mark.asyncio
async def test_tx_capability_excludes_power_control_with_unsupported_power() -> None:
    """MOR-433/MOR-6177: the RFPOWER API keeps radio power state unsupported."""
    power_path = FieldPath.global_("tx_state", "power_on")
    state = FakeRigctldState(
        dump_state_get_level="0x1",
        dump_state_set_level="0x1",
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            # Capability set advertises PTT TX but not power control the
            # daemon never listed.
            assert CAP_TX in radio.capabilities
            assert isinstance(radio, PhysicalWriteReadbackCapable)
            assert isinstance(radio, PowerControlCapable)
            assert CAP_POWER_CONTROL not in radio.capabilities
            assert "power" not in radio.capabilities
            # The power-state pair itself stays refused: no wire command
            # exists for it on this backend (MOR-433).
            with pytest.raises(CommandError):
                await radio.get_powerstat()

            # The acquisition profile surfaces power as UNSUPPORTED — not a
            # default or observed value — and excludes it from polling.
            profile = build_external_rigctld_acquisition_profile(vfo_supported=True)
            power_capability = profile.capability_for(power_path)
            assert power_capability.availability is FieldAvailability.UNSUPPORTED
            assert power_capability.can_poll is False
            assert power_capability.supported_controls == ()
        finally:
            await radio.disconnect()


def test_filter_width_command_response_metadata_matches_adapter_behavior() -> None:
    profile = build_external_rigctld_acquisition_profile(vfo_supported=True)
    capability = profile.capability_for(
        FieldPath.active("main", "freq_mode", "filter_width")
    )

    assert capability.can_poll is True
    assert capability.command_response_observable is False
    assert "poll" in capability.diagnostic.lower()


@pytest.mark.asyncio
async def test_vfo_observation_available_when_rigctld_supports_it() -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)

            observation = await adapter.read_active_vfo()

            assert observation is not None
            assert str(observation.path) == "receiver.main.vfo.active_slot"
            assert observation.value == "A"
            assert observation.source.source == "hamlib_response"
            assert observation.max_age == 8.0
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_ptt_and_slow_control_reads_cover_declared_rigctld_capabilities() -> None:
    # MOR-6232: the ``preamp_db = 12`` reading maps to level 1 only
    # through the daemon's own list.
    state = FakeRigctldState(dump_state_model_id=1, preamp_db_values=(12, 20))
    async with FakeRigctldServer(state=state) as server:
        server.state.ptt = 1
        server.state.preamp_db = 12
        server.state.att_db = 18
        server.state.nb = 1
        server.state.nr = 0
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)

            observations = (
                await adapter.read_ptt(),
                *(await adapter.read_slow_controls()),
            )

            assert [str(item.path) for item in observations] == [
                "global.tx_state.ptt",
                "receiver.main.operator_controls.rf_gain",
                "receiver.main.operator_controls.af_level",
                "receiver.main.operator_controls.preamp",
                "receiver.main.operator_controls.att",
                "receiver.main.operator_toggles.nb",
                "receiver.main.operator_toggles.nr",
            ]
            assert [item.value for item in observations] == [
                True,
                pytest.approx(128 / 255),
                pytest.approx(76 / 255),
                1,
                18,
                True,
                False,
            ]
            assert observations[0].max_age == 8.0
            assert all(item.max_age == 120.0 for item in observations[1:])
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_rigctld_client_observation_poller_intervals_come_from_the_acquisition_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            declared = build_external_rigctld_acquisition_profile(vfo_supported=True)
            preamp = FieldPath.receiver("main", "operator_controls", "preamp")
            # 3.5 and 41.0 replace the 2.0 and 30.0 this profile declares, so
            # the assertion below fails if either loop period comes from
            # anywhere but the profile.
            retuned = replace(
                declared,
                default_policy=replace(declared.default_policy, cadence_seconds=3.5),
                field_policies={
                    path: (
                        replace(policy, cadence_seconds=41.0)
                        if path == preamp
                        else policy
                    )
                    for path, policy in declared.field_policies.items()
                },
            )
            monkeypatch.setattr(
                "rigplane.backends.rigctld_client.observations"
                ".build_external_rigctld_acquisition_profile",
                lambda **_kwargs: retuned,
            )
            poller = radio.create_observation_poller(
                callback=lambda _observations: None
            )
            started: list[tuple[str, float]] = []

            def _record_loop(poll: object, interval: float) -> object:
                started.append((getattr(poll, "__name__", repr(poll)), interval))
                return asyncio.sleep(0)

            monkeypatch.setattr(poller, "_run_loop", _record_loop)

            await poller.start()
            await poller.stop()

            assert started == [
                ("_poll_medium", retuned.default_policy.cadence_seconds),
                ("_poll_slow", retuned.policy_for(preamp).cadence_seconds),
            ]
        finally:
            await radio.disconnect()


def test_external_rigctld_poll_intervals_reject_a_cadence_free_policy() -> None:
    declared = build_external_rigctld_acquisition_profile(vfo_supported=True)
    cadence_free = replace(
        declared,
        default_policy=replace(declared.default_policy, cadence_seconds=None),
    )

    with pytest.raises(ValueError, match="cadence_seconds is required"):
        resolve_external_rigctld_poll_intervals(cadence_free)


def _observed_ptt_poller(
    radio: RigctldClientRadio, clock: FreshnessClock
) -> tuple[StateStore, RigctldClientObservationPoller]:
    store = StateStore(freshness_clock=clock)
    poller = RigctldClientObservationPoller(
        radio,
        callback=lambda batch: [store.apply(item) for item in batch],
        clock=clock.now,
        medium_interval=_MEDIUM_INTERVAL,
        slow_interval=_SLOW_INTERVAL,
    )
    poller.bind_provider_generation(
        capture=lambda: store.provider_generation,
        advance=store.begin_provider_generation,
    )
    return store, poller


@pytest.mark.asyncio
@pytest.mark.parametrize("ptt", (0, 1), ids=("off", "on"))
@pytest.mark.parametrize("vfo_error", (False, True), ids=("vfo-ok", "vfo-error"))
async def test_observed_ptt_arrives_before_later_vfo_read(
    ptt: int, vfo_error: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with FakeRigctldServer() as server:
        server.state.ptt = ptt
        async with RigctldClientRadio(host=server.host, port=server.port) as radio:
            clock = FreshnessClock(start=50.0)
            store, poller = _observed_ptt_poller(radio, clock)
            expected = ObservedPtt.ON if ptt else ObservedPtt.OFF
            original = RigctldClientObservationAdapter.read_active_vfo

            async def later_read(
                adapter: RigctldClientObservationAdapter,
            ) -> Observation | None:
                assert project_observed_ptt(store.snapshot()) is expected, (
                    "PTT reply was not published before the next read"
                )
                clock.advance(3.0)
                return await original(adapter)

            monkeypatch.setattr(
                RigctldClientObservationAdapter, "read_active_vfo", later_read
            )
            if vfo_error:
                server.behavior.malformed_responses["v"] = b"invalid-vfo\n"
                with pytest.raises(CommandError):
                    await poller._poll_medium()  # noqa: SLF001
            else:
                await poller._poll_medium()  # noqa: SLF001
            field = store.snapshot().field(OBSERVED_PTT_PATH)
            assert field.value is expected
            assert field.provider_generation == store.provider_generation == 0
            assert field.last_observed_monotonic == 50.0
            profile = build_external_rigctld_acquisition_profile(vfo_supported=True)
            assert (
                field.max_age
                == profile.policy_for(OBSERVED_PTT_PATH).freshness_ttl_seconds
            )
            assert field.source.source == "hamlib_response"
            assert field.source.provider == "external_rigctld"
            assert field.source.transport == "rigctld"
            assert field.source.native_id == "t"
            assert server.commands_seen.count("t") == 1
            reading = await radio.read_transmit_state()
            assert reading.value is bool(ptt)
            assert reading.source == "hamlib_response"
            assert reading.verified_readback is False
            assert field.max_age is not None
            clock.advance(field.max_age)
            store.mark_stale_due()
            assert project_observed_ptt(store.snapshot()) is ObservedPtt.UNKNOWN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    (b"9\n", b"RPRT -4\n", b"RPRT -8\n"),
    ids=("malformed", "unsupported", "read-error"),
)
async def test_observed_ptt_read_error_replaces_seeded_on_with_unknown(
    reply: bytes,
) -> None:
    async with FakeRigctldServer() as server:
        server.state.ptt = 1
        async with RigctldClientRadio(host=server.host, port=server.port) as radio:
            clock = FreshnessClock(start=50.0)
            store, poller = _observed_ptt_poller(radio, clock)
            adapter = RigctldClientObservationAdapter(radio, clock=clock.now)
            seed = await adapter.read_ptt()
            assert seed.value is True and str(seed.path) == "global.tx_state.ptt"
            store.apply(replace(seed, path=OBSERVED_PTT_PATH, value=ObservedPtt.ON))
            server.behavior.malformed_responses["t"] = reply
            with pytest.raises(CommandError):
                await adapter.read_ptt()
            # MOR-4456: a refused `t` no longer raises out of the cycle — the
            # unknown is published and the cycle continues past it.
            await poller._poll_medium()  # noqa: SLF001
            assert project_observed_ptt(store.snapshot()) is ObservedPtt.UNKNOWN, (
                "failed current PTT read retained ON evidence"
            )
            field = store.snapshot().field(OBSERVED_PTT_PATH)
            assert field.value is ObservedPtt.UNKNOWN
            assert field.provider_generation == store.provider_generation == 0
            assert radio.radio_state.ptt is True
            assert "v" in server.commands_seen, (
                "the cycle must continue to the VFO read past a refused `t`"
            )


@pytest.mark.asyncio
async def test_disconnect_invalidates_observed_ptt_without_another_poll() -> None:
    async with FakeRigctldServer() as server:
        server.state.ptt = 1
        async with RigctldClientRadio(host=server.host, port=server.port) as radio:
            clock = FreshnessClock(start=50.0)
            store, _poller = _observed_ptt_poller(radio, clock)
            adapter = RigctldClientObservationAdapter(radio, clock=clock.now)
            seed = await adapter.read_ptt()
            store.apply(replace(seed, path=OBSERVED_PTT_PATH, value=ObservedPtt.ON))
            assert project_observed_ptt(store.snapshot()) is ObservedPtt.ON
            count = server.commands_seen.count("t")
            await radio.disconnect()
            assert store.provider_generation == 1
            assert project_observed_ptt(store.snapshot()) is ObservedPtt.UNKNOWN
            assert server.commands_seen.count("t") == count


@pytest.mark.asyncio
@pytest.mark.parametrize("read_error", (False, True), ids=("success", "error"))
async def test_retired_ptt_completion_cannot_replace_current_observation(
    read_error: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with FakeRigctldServer() as server:
        server.state.ptt = 1
        async with RigctldClientRadio(host=server.host, port=server.port) as radio:
            clock = FreshnessClock(start=50.0)
            store, poller = _observed_ptt_poller(radio, clock)
            original = RigctldClientObservationAdapter.read_ptt
            entered, release = asyncio.Event(), asyncio.Event()
            held = False

            async def delayed(adapter: RigctldClientObservationAdapter) -> Observation:
                nonlocal held
                if held:
                    return await original(adapter)
                held = True
                try:
                    outcome: Observation | CommandError = await original(adapter)
                except CommandError as exc:
                    outcome = exc
                entered.set()
                await release.wait()
                if isinstance(outcome, CommandError):
                    raise outcome
                return outcome

            monkeypatch.setattr(RigctldClientObservationAdapter, "read_ptt", delayed)
            if read_error:
                server.behavior.unsupported_commands.add("t")
            task = asyncio.create_task(poller._poll_medium())  # noqa: SLF001
            try:
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                await radio.disconnect()
                assert store.provider_generation == 1
                server.behavior.unsupported_commands.clear()
                server.state.ptt = 0
                await radio.connect()
                await poller._poll_medium()  # noqa: SLF001
                assert project_observed_ptt(store.snapshot()) is ObservedPtt.OFF
                current = store.snapshot().field(OBSERVED_PTT_PATH)
                assert current.provider_generation == 1
                release.set()
                # MOR-4456: a retired refused `t` completes as unknown without
                # raising, so both arms await the task directly now.
                await task
                assert store.snapshot().field(OBSERVED_PTT_PATH) == current, (
                    "retired PTT completion replaced current evidence"
                )
                server.state.ptt = 1
                await poller._poll_medium()  # noqa: SLF001
                assert project_observed_ptt(store.snapshot()) is ObservedPtt.ON
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_ptt_read_does_not_publish_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with FakeRigctldServer() as server:
        server.state.ptt = 1
        async with RigctldClientRadio(host=server.host, port=server.port) as radio:
            clock = FreshnessClock(start=50.0)
            store, poller = _observed_ptt_poller(radio, clock)
            original = RigctldClientObservationAdapter.read_ptt
            adapter = RigctldClientObservationAdapter(radio, clock=clock.now)
            seed = await original(adapter)
            store.apply(replace(seed, path=OBSERVED_PTT_PATH, value=ObservedPtt.ON))
            current = store.snapshot().field(OBSERVED_PTT_PATH)
            entered, release = asyncio.Event(), asyncio.Event()

            async def delayed(adapter: RigctldClientObservationAdapter) -> Observation:
                result = await original(adapter)
                entered.set()
                await release.wait()
                return result

            monkeypatch.setattr(RigctldClientObservationAdapter, "read_ptt", delayed)
            task = asyncio.create_task(poller._poll_medium())  # noqa: SLF001
            try:
                await asyncio.wait_for(entered.wait(), timeout=2.0)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert task.cancelled()
                assert store.snapshot().field(OBSERVED_PTT_PATH) == current
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def test_observed_ptt_profile_declares_polling_without_write_controls() -> None:
    profile = build_external_rigctld_acquisition_profile(vfo_supported=True)
    capability = profile.capability_for(OBSERVED_PTT_PATH)

    assert capability.path == OBSERVED_PTT_PATH
    assert capability.availability is FieldAvailability.SUPPORTED, (
        "canonical observed PTT is missing supported capability metadata"
    )
    assert capability.polling is True
    assert capability.can_poll is True
    assert OBSERVED_PTT_PATH in profile.pollable_paths()
    assert capability.supported_controls == ()
    assert capability.command_response_observable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["FT-991A", "IC-7300"])
@pytest.mark.parametrize("code", [-5, -6])
async def test_silent_radio_rprt_timeout_flips_readiness_and_health(
    model: str, code: int
) -> None:
    """MOR-6327: RPRT -5/-6 are unanswered reads, not answers.

    Three silent ``f`` reads flip ``serial_no_reply``/``radio_ready`` and the
    health cause; the first real answer clears the tally without a reconnect.
    """
    from rigplane.web.runtime_helpers import classify_radio_health
    from rigplane.web.web_startup import _abort_on_startup_defect

    behavior = FakeRigctldBehavior(
        malformed_responses={"f": f"RPRT {code}\n".encode("ascii")}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model=model)
        await radio.connect()
        try:
            assert radio.radio_ready is True
            scheduler = AcquisitionScheduler(
                profile=build_external_rigctld_acquisition_profile(vfo_supported=True)
            )
            radio._acquisition_scheduler = scheduler  # noqa: SLF001
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            for _ in range(3):
                with pytest.raises(RigctldCommandError):
                    await adapter.read_freq()
            assert radio._critical_read_timeouts != {}  # noqa: SLF001
            assert radio.serial_no_reply is True
            assert radio.radio_ready is False
            assert radio.connected is True
            assert classify_radio_health(radio)["likelyCause"] == "radio_not_responding"
            defect = scheduler.startup_defect
            assert defect is not None
            assert defect.reason_code is StartupAbortReason.DECLARED_READ_TIMEOUT
            assert defect.command == "f"
            assert defect.frame == f"RPRT {code}"
            with pytest.raises(StartupAborted) as abort:
                _abort_on_startup_defect(scheduler)
            assert f"frame 'RPRT {code}'" in str(abort.value)
            assert abort.value.critical_read is not None
            assert abort.value.critical_read.outcome == "unanswered"
            behavior.malformed_responses.clear()
            observation = await adapter.read_freq()
            assert observation.value == 14_074_000
            assert radio.serial_no_reply is False
            assert radio.radio_ready is True
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_open_page_sees_rigctld_readiness_before_next_poll_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rigplane.core._bounded_queue import BoundedQueue
    from rigplane.web import server as web_server
    from rigplane.web._delta_encoder import apply_delta

    clock = VirtualClock(start=asyncio.get_running_loop().time())
    clock.scope_to(monkeypatch, web_server)
    monkeypatch.setattr(RigctldClientObservationPoller, "start", AsyncMock())
    monkeypatch.setattr(web_server.StateFreshnessService, "run", AsyncMock())

    async with FakeRigctldServer() as daemon:
        async with RigctldClientRadio(host=daemon.host, port=daemon.port) as radio:
            server = web_server.WebServer(
                radio, web_server.WebConfig(host="127.0.0.1", port=0, discovery=False)
            )
            try:
                await server.start()
                poller = server._state_poller  # noqa: SLF001
                assert isinstance(poller, RigctldClientObservationPoller)
                queue = BoundedQueue[dict[str, Any]](maxsize=16)
                page = server.register_control_event_queue(queue)["data"]
                assert page["connection"]["radioReady"] is True

                daemon.behavior.malformed_responses["f"] = b"RPRT -5\n"
                for attempt in range(1, 4):
                    clock.advance(1.0)
                    with pytest.raises(RigctldCommandError):
                        await poller._poll_medium()  # noqa: SLF001
                    if attempt < 3:
                        assert queue.empty()

                event = queue.get_nowait()
                assert event["type"] == "state_update"
                page = apply_delta(page, event["data"])
                assert page["connection"]["radioReady"] is False
                assert page["radioHealth"]["likelyCause"] == "radio_not_responding"

                mode_started = asyncio.Event()
                finish_mode = asyncio.Event()
                get_mode = radio.get_mode

                async def slow_mode(receiver: int = 0) -> tuple[str, int | None]:
                    mode_started.set()
                    await finish_mode.wait()
                    return await get_mode(receiver)

                monkeypatch.setattr(radio, "get_mode", slow_mode)
                daemon.behavior.malformed_responses.clear()
                clock.advance(1.0)
                poll = asyncio.create_task(poller._poll_medium())  # noqa: SLF001
                try:
                    await await_until(
                        mode_started.is_set, description="mode read pending"
                    )
                    event = queue.get_nowait()
                    assert event["type"] == "state_update"
                    page = apply_delta(page, event["data"])
                    assert page["connection"]["radioReady"] is True
                    assert page["radioHealth"]["readiness"] == "ready"
                    assert not poll.done()
                finally:
                    finish_mode.set()
                    await poll
            finally:
                await server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["FT-991A", "IC-7300"])
@pytest.mark.parametrize("code", [-9, -11])
async def test_answered_rprt_codes_keep_radio_ready(model: str, code: int) -> None:
    """MOR-6327: any other RPRT code still counts as an answer."""
    from rigplane.web.runtime_helpers import classify_radio_health

    behavior = FakeRigctldBehavior(
        malformed_responses={"f": f"RPRT {code}\n".encode("ascii")}
    )
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port, model=model)
        await radio.connect()
        try:
            scheduler = AcquisitionScheduler(
                profile=build_external_rigctld_acquisition_profile(vfo_supported=True)
            )
            radio._acquisition_scheduler = scheduler  # noqa: SLF001
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            for _ in range(3):
                with pytest.raises(RigctldCommandError):
                    await adapter.read_freq()
            assert radio._critical_read_timeouts == {}  # noqa: SLF001
            assert radio.serial_no_reply is False
            assert radio.radio_ready is True
            assert classify_radio_health(radio)["likelyCause"] == "unknown"
            defect = scheduler.startup_defect
            assert defect is not None
            assert defect.reason_code is StartupAbortReason.DECLARED_READ_REFUSED
            assert defect.command == "f"
            assert defect.frame == f"RPRT {code}"
        finally:
            await radio.disconnect()


# ---------------------------------------------------------------------------
# Meters and output power (MOR-6177)
# ---------------------------------------------------------------------------

_S_METER_PATH = FieldPath.receiver("main", "meters", "s_meter")
_POWER_METER_PATH = FieldPath.global_("meters", "power")
_SWR_METER_PATH = FieldPath.global_("meters", "swr")
_POWER_LEVEL_PATH = FieldPath.global_("operator_controls", "power_level")


@pytest.mark.asyncio
@pytest.mark.parametrize("strength_db", [-54, -6, 0, 20])
async def test_s_meter_observation_publishes_db_relative_to_s9(
    strength_db: int,
) -> None:
    """STRENGTH is already the contract's engineering unit: dB re S9.

    The points cover S0, S8, S9 itself and above S9; the value passes
    straight through with the calibrated quality the web UI reads for the
    engineering domain.
    """
    state = FakeRigctldState(strength_db=strength_db)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            observations = await adapter.read_meters(transmitting=False)
            assert len(observations) == 1
            observation = observations[0]
            assert observation.path == _S_METER_PATH
            assert observation.value == strength_db
            assert "calibrated" in observation.quality
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("meter_reading", "expected"), [(0.0, 0), (0.5, 128), (1.0, 255)]
)
async def test_tx_meter_observations_power_raw_and_swr_ratio(
    meter_reading: float, expected: int
) -> None:
    """RFPOWER_METER is relative (raw domain, no watts); SWR is a true ratio."""
    state = FakeRigctldState(ptt=1, power_meter=meter_reading, swr=1.5)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            observations = await adapter.read_meters(transmitting=True)
            by_name = {
                observation.path.name: observation for observation in observations
            }
            assert by_name["power"].path == _POWER_METER_PATH
            assert by_name["power"].value == expected
            assert "uncalibrated" in by_name["power"].quality
            assert by_name["swr"].path == _SWR_METER_PATH
            assert by_name["swr"].value == pytest.approx(1.5)
            assert "calibrated" in by_name["swr"].quality
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_meters_absent_when_the_daemon_does_not_list_them() -> None:
    """A meter exists only when the daemon lists the level: never polled."""
    state = FakeRigctldState(
        dump_state_get_level="0x1",
        dump_state_set_level="0x1",
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            assert await adapter.read_meters(transmitting=False) == ()
            assert await adapter.read_meters(transmitting=True) == ()
            assert await adapter.read_power_level_observations() == ()
            assert not any(
                command.startswith(("l STRENGTH", "l RFPOWER", "l SWR"))
                for command in server.commands_seen
            )
        finally:
            await radio.disconnect()


def test_meter_paths_declared_only_with_listed_levels() -> None:
    """The contract carries the level statement per direction."""
    from rigplane.backends.rigctld_client.transport import RigctldLevelSupport

    profile = build_external_rigctld_acquisition_profile(vfo_supported=True)
    for path in (_S_METER_PATH, _POWER_METER_PATH, _SWR_METER_PATH, _POWER_LEVEL_PATH):
        assert not profile.capability_for(path).can_poll

    support = RigctldLevelSupport(
        strength=True,
        power_meter=False,
        swr=True,
        rfpower_get=True,
        rfpower_set=False,
    )
    profile = build_external_rigctld_acquisition_profile(
        vfo_supported=True, level_support=support
    )
    assert profile.capability_for(_S_METER_PATH).can_poll
    assert not profile.capability_for(_POWER_METER_PATH).can_poll
    assert profile.capability_for(_SWR_METER_PATH).can_poll
    power_level = profile.capability_for(_POWER_LEVEL_PATH)
    # MOR-181: a control exists only when the daemon lists both reading
    # and setting it -- a get-only RFPOWER publishes no powerLevel, so
    # the web UI offers no slider whose write would fail.
    assert not power_level.can_poll
    assert power_level.supported_controls == ()


@pytest.mark.asyncio
async def test_read_only_rf_power_publishes_no_power_level() -> None:
    """A get-only RFPOWER listing leaves the setting unsupported as well."""
    state = FakeRigctldState(
        dump_state_get_level=hex((1 << 12) | (1 << 30)),
        dump_state_set_level="0x0",
        # A daemon that lists no funcs either: the slow lane then holds
        # nothing at all, so the ``commands_seen == []`` pin below keeps
        # its whole strength (NB/NR ride the func masks, MOR-181).
        dump_state_get_func="0x0",
        dump_state_set_func="0x0",
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert not radio.supports_command("get_rf_power")
            assert not radio.supports_command("set_rf_power")
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            assert await adapter.read_power_level_observations() == ()
            published: list[Observation] = []
            poller = radio.create_observation_poller(callback=published.extend)
            server.commands_seen.clear()
            await poller._poll_slow()  # noqa: SLF001
            assert "power_level" not in {
                observation.path.name for observation in published
            }
            assert server.commands_seen == []
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_failed_meter_read_publishes_nothing_and_backs_off() -> None:
    """A refused meter publishes nothing, keeps the link and the radio-ready
    tally, and is not re-asked at full rate."""
    behavior = FakeRigctldBehavior(malformed_responses={"l STRENGTH": b"RPRT -9\n"})
    async with FakeRigctldServer(behavior=behavior) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            assert await adapter.read_meters(transmitting=False) == ()
            assert radio.connected
            assert radio._critical_read_timeouts == {}  # noqa: SLF001
            assert radio.serial_no_reply is False
            # Backoff: the refused level is not re-asked on the next cycle.
            assert await adapter.read_meters(transmitting=False) == ()
            assert server.commands_seen.count("l STRENGTH") == 1
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_transmit_meters_poll_only_while_transmitting() -> None:
    """The medium tier reads STRENGTH in receive and the TX meters on PTT."""
    state = FakeRigctldState(strength_db=-30)
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            published: list[Observation] = []
            poller = radio.create_observation_poller(callback=published.extend)
            await poller._poll_medium()  # noqa: SLF001
            assert "l STRENGTH" in server.commands_seen
            assert "l RFPOWER_METER" not in server.commands_seen
            assert "l SWR" not in server.commands_seen
            assert _S_METER_PATH in {observation.path for observation in published}

            server.commands_seen.clear()
            state.ptt = 1
            await poller._poll_medium()  # noqa: SLF001
            assert "l STRENGTH" not in server.commands_seen
            assert "l RFPOWER_METER" in server.commands_seen
            assert "l SWR" in server.commands_seen
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_rigctld_session_polls_meters_without_reading_rfpower() -> None:
    state = FakeRigctldState(
        dump_state_get_level=hex((1 << 12) | (1 << 28) | (1 << 30) | (1 << 32)),
        dump_state_set_level=hex(1 << 12),
    )
    async with FakeRigctldServer(state=state) as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            published: list[Observation] = []
            poller = radio.create_observation_poller(callback=published.extend)
            for _ in range(2):
                await poller._poll_medium()  # noqa: SLF001
                await poller._poll_slow()  # noqa: SLF001

            await radio.set_mode("LSB", filter_width=1800)
            # Simulate PTT readback from the fake; no key command is needed.
            state.ptt = 1
            await poller._poll_medium()  # noqa: SLF001
            await poller._poll_slow()  # noqa: SLF001

            assert "M LSB 1800" in server.commands_seen
            assert radio.radio_state.main.mode == "LSB"
            assert {"l STRENGTH", "l SWR", "l RFPOWER_METER"}.issubset(
                server.commands_seen
            )
            assert not any(
                command.split()[:2] in (["l", "RFPOWER"], [r"\get_level", "RFPOWER"])
                for command in server.commands_seen
            )
            assert _POWER_LEVEL_PATH not in {item.path for item in published}
            profile = radio.provider_acquisition_profile()
            power = profile.capability_for(_POWER_LEVEL_PATH)
            assert not power.can_poll
            assert power.supported_controls == ()
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_set_power_queue_command_is_refused_before_io() -> None:
    from rigplane._poller_types import SetPower

    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            poller = radio.create_observation_poller(callback=lambda batch: None)
            before = list(server.commands_seen)
            with pytest.raises(CommandError, match="RFPOWER"):
                await poller._execute_command(SetPower(128))  # noqa: SLF001
            with pytest.raises(CommandError):
                await poller._execute_command(SetPower(5, unit="watts"))  # noqa: SLF001
            assert server.commands_seen == before
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_web_rfpower_request_is_refused_before_queueing() -> None:
    from rigplane.web.handlers.control import ControlHandler
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.web.transport import Connection

    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            web = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
            handler = ControlHandler(
                AsyncMock(spec=Connection),
                radio,
                "9.9.9",
                radio.model,
                server=web,
                session_id="test",
                clock=_clock,
            )
            before = list(server.commands_seen)
            for command in ("set_rf_power", "set_power"):
                with pytest.raises(ValueError, match="not supported"):
                    await handler._enqueue_command(  # noqa: SLF001
                        command, {"level": 0.5}
                    )
            assert not web.command_queue.has_commands
            assert server.commands_seen == before
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_tci_reports_zero_drive_without_daemon_rfpower() -> None:
    from rigplane.tci_adapter.handler import TciAdapterHandler

    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            handler = TciAdapterHandler(
                radio=radio, state_store=StateStore(), owner="test", clock=_clock
            )
            lines = await handler.on_connect()
            assert "drive:0,0;" in lines
            assert "tune_drive:0,0;" in lines

            for name in ("drive", "tune_drive"):
                expected = (f"{name}:0,0;",)
                read = await handler.on_command(name, ("0",))
                assert read.to_sender == read.to_others == expected
                write = await handler.on_command(name, ("0", "50"))
                assert write.to_sender == expected
                assert write.to_others == ()
            assert not any(
                command.split()[:2]
                in (["l", "RFPOWER"], [r"\get_level", "RFPOWER"], ["L", "RFPOWER"])
                for command in server.commands_seen
            )
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_zero_frequency_counts_as_unanswered_and_recovers() -> None:
    """MOR-6327: a frequency of 0 Hz is an unanswered read, not a reading.

    A SmartSDR radio with no open slice answers ``f`` with ``0``: three
    such reads flip ``serial_no_reply``/``radio_ready`` at the existing
    limit without writing 0 to state or publishing it, and the first real
    frequency clears the tally without a reconnect.
    """
    from rigplane.web.runtime_helpers import classify_radio_health

    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        await radio.connect()
        try:
            assert radio.radio_ready is True
            scheduler = AcquisitionScheduler(
                profile=build_external_rigctld_acquisition_profile(vfo_supported=True)
            )
            radio._acquisition_scheduler = scheduler  # noqa: SLF001
            adapter = RigctldClientObservationAdapter(radio, clock=_clock)
            observation = await adapter.read_freq()
            assert observation.value == 14_074_000
            assert radio.radio_state.main.freq == 14_074_000

            server.state.frequency_hz = 0
            for _ in range(3):
                with pytest.raises(RadioTimeoutError):
                    await adapter.read_freq()
            assert radio.radio_state.main.freq == 14_074_000
            assert radio.serial_no_reply is True
            assert radio.radio_ready is False
            assert radio.connected is True
            assert classify_radio_health(radio)["likelyCause"] == "radio_not_responding"
            defect = scheduler.startup_defect
            assert defect is not None
            assert defect.reason_code is StartupAbortReason.DECLARED_READ_TIMEOUT

            server.state.frequency_hz = 14_074_000
            observation = await adapter.read_freq()
            assert observation.value == 14_074_000
            assert radio.serial_no_reply is False
            assert radio.radio_ready is True
        finally:
            await radio.disconnect()
