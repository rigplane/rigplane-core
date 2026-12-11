from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.core.tx_observation import TxStateReading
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
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import attach_managed_tx_composition
from test_managed_tx_production_fake_wire import _http_tx_command, _wait_for_settlement


class ArmReadRadio:
    def __init__(self, model: str, failure: str) -> None:
        self.profile = resolve_radio_profile(model=model)
        self.model = self.profile.model
        self.capabilities = set(self.profile.capabilities)
        self.connected = self.radio_ready = True
        self.failure = failure
        self.reads = 0
        self.operations = []
        self.retry_started = asyncio.Event()
        self.retry_release = asyncio.Event()
        self.retry_cancelled = asyncio.Event()
        self.block_retry = False
        self.value: bool | None = None

    async def set_ptt(self, _on: bool) -> None:
        raise AssertionError("raw PTT bypass")

    async def read_transmit_state(self) -> TxStateReading:
        self.reads += 1
        if self.block_retry and self.reads > 1:
            self.retry_started.set()
            try:
                await self.retry_release.wait()
            except asyncio.CancelledError:
                self.retry_cancelled.set()
                raise
        if self.failure == "exception":
            raise TimeoutError("private detail: /Users/private/radio")
        return TxStateReading(
            value=self.value,
            failure="timeout" if self.value is None else None,
            verified_readback=self.value is not None,
        )

    async def actuate(self, _token, operation, *, is_current):
        if not is_current():
            return ActuationResult.REJECTED
        self.operations.append(operation)
        return ActuationResult.ACCEPTED


async def stack(tmp_path, model="IC-705", failure="unknown"):
    radio = ArmReadRadio(model, failure)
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
    try:
        assert radio.operations == []
        radio.block_retry = True
        await virtual_clock.elapse(1.1)
        assert radio.retry_started.is_set()
        assert not radio.retry_release.is_set()
        if ingress == "web":
            await _http_tx_command(server, "ptt_on")
        else:
            assert (await handler.execute(parse_line("T 1"), session_id="cat")).ok
        await _wait_for_settlement(composition)
        assert radio.operations == [ActuationOperation.PTT_ON]
        if ingress == "web":
            await _http_tx_command(server, "force_off")
        else:
            assert (await handler.execute(parse_line("T 0"), session_id="cat")).ok
        await _wait_for_settlement(composition)
        assert radio.operations[-1] is ActuationOperation.FORCE_RECEIVE
        assert not radio.retry_release.is_set()
    finally:
        await composition.shutdown(asyncio.Event())
    assert radio.retry_cancelled.is_set()


async def test_arm_errors_are_bounded_sanitized_and_in_support_logs(
    tmp_path, virtual_clock, caplog
):
    log_path = tmp_path / "rigplane.log"
    file_handler = logging.FileHandler(log_path)
    logger = logging.getLogger("rigplane")
    logger.addHandler(file_handler)
    try:
        radio, composition, _server, _handler = await stack(
            tmp_path, failure="exception"
        )
        try:
            await virtual_clock.elapse(4)
            assert radio.reads == 4
            assert radio.operations == []
            errors = [r for r in caplog.records if r.levelno == logging.ERROR]
            assert len(errors) == 4
            for record in errors:
                assert "read_transmit_state" in record.getMessage()
                assert "IC-705" in record.getMessage()
                assert record.exc_info is None
                assert "/Users/" not in record.getMessage()
            out = tmp_path / "support"
            out.mkdir()
            LogsContributor().contribute(SimpleNamespace(log_dir=tmp_path), out)
            support_log = (out / "rigplane.log").read_text()
            assert support_log.count("managed TX arming failed") == 4
            assert "/Users/" not in support_log
        finally:
            await composition.shutdown(asyncio.Event())
    finally:
        logger.removeHandler(file_handler)
        file_handler.close()


@pytest.mark.parametrize("teardown", ["disconnect", "shutdown"])
async def test_disconnect_cancels_inflight_retry_without_an_error(
    tmp_path, virtual_clock, caplog, teardown
):
    radio, composition, _server, _handler = await stack(tmp_path)
    radio.block_retry = True
    await virtual_clock.elapse(1.1)
    assert radio.retry_started.is_set()
    caplog.clear()
    try:
        if teardown == "disconnect":
            await composition.transport_unavailable(radio)
        else:
            await composition.shutdown(asyncio.Event())
        assert radio.retry_cancelled.is_set()
        await virtual_clock.elapse(5)
        assert not [r for r in caplog.records if r.levelno == logging.ERROR]
        assert radio.reads == 2
        assert ActuationOperation.PTT_ON not in radio.operations
    finally:
        await composition.shutdown(asyncio.Event())


async def test_read_retry_recovers_and_positive_tx_still_refuses(
    tmp_path, virtual_clock
):
    radio, composition, server, handler = await stack(tmp_path)
    try:
        generation = composition._active_provider.provider_generation
        radio.value = True
        await virtual_clock.elapse(1.1)
        assert radio.reads == 2
        assert composition._arm_retry_task.done()
        assert composition._active_provider.provider_generation == generation
        assert radio.operations == []
        server.command_state_store.apply_current(
            Observation(
                path=FieldPath.global_("tx_state", "ptt"),
                value=True,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=asyncio.get_running_loop().time(),
                max_age=30,
            )
        )
        response = await handler.execute(parse_line("T 1"), session_id="cat")
        assert not response.ok
        assert radio.operations == []
        # An operator release remains available with positive external TX.
        assert (await handler.execute(parse_line("T 0"), session_id="cat")).ok
        await _wait_for_settlement(composition)
        assert radio.operations[-1] is ActuationOperation.FORCE_RECEIVE
    finally:
        await composition.shutdown(asyncio.Event())


async def test_startup_read_racing_command_path_retirement_is_not_an_error(
    tmp_path, virtual_clock, caplog
):
    radio = ArmReadRadio("IC-705", "unknown")
    radio.reads = 1
    radio.block_retry = True
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    store = StateStore()
    store.begin_provider_generation()
    await composition.transport_ready(radio)
    activation = asyncio.create_task(composition.bind_state_store(store))
    await radio.retry_started.wait()
    retirement = asyncio.create_task(
        composition.release_command_path(radio, 5, eligible=True)
    )
    await virtual_clock.elapse(0)
    assert composition.authority.provider_retiring
    radio.retry_release.set()
    try:
        await activation
        await retirement
        assert not [r for r in caplog.records if r.levelno == logging.ERROR]
        assert composition._arm_retry_task is None
    finally:
        await composition.shutdown(asyncio.Event())


async def test_reconnect_starts_a_new_read_retry_without_gating_ptt(
    tmp_path, virtual_clock
):
    radio, composition, server, _handler = await stack(tmp_path)
    try:
        first = composition._arm_retry_task
        generation = composition._active_provider.provider_generation
        await composition.transport_unavailable(radio)
        assert first.cancelled()
        server.command_state_store.begin_provider_generation()
        await composition.transport_ready(object())
        assert composition._active_provider.provider_generation > generation
        assert composition._arm_retry_task is not first
        await _http_tx_command(server, "ptt_on")
        await _wait_for_settlement(composition)
        assert radio.operations[-1] is ActuationOperation.PTT_ON
        await _http_tx_command(server, "force_off")
        await _wait_for_settlement(composition)
        assert radio.operations[-1] is ActuationOperation.FORCE_RECEIVE
    finally:
        await composition.shutdown(asyncio.Event())
