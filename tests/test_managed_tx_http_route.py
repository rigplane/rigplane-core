"""HTTP ingress contracts for the composed managed-transmit authority."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass

import pytest

from rigplane.core.state_pipeline_contracts import Observation, SourceMetadata
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
from rigplane.runtime.managed_tx_authority import ManagedTxProjection
from rigplane.runtime.managed_tx_config import ManagedTxTotConfig
from rigplane.runtime.managed_tx_state import (
    ManagedTxIntent,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ManagedTxState,
    ReleasePlan,
)
from rigplane.web.server import WebConfig, WebServer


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
    def payload(self) -> dict[str, object]:
        body = self.buffer.split(b"\r\n\r\n", 1)[1]
        return json.loads(body or b"{}")


def _reader(payload: dict[str, object]) -> tuple[asyncio.StreamReader, dict[str, str]]:
    body = json.dumps(payload).encode()
    reader = asyncio.StreamReader()
    reader.feed_data(body)
    reader.feed_eof()
    return reader, {"content-length": str(len(body))}


@dataclass
class _Submission:
    outcome: ManagedTxOutcome
    settlement_waits: int = 0

    async def wait_settlement(self) -> None:
        self.settlement_waits += 1
        raise AssertionError("HTTP admission waited for provider settlement")


class _Authority:
    def __init__(self) -> None:
        self.calls: list[object] = []
        self.submissions: list[_Submission] = []
        self.configured_tot_seconds: float | None = 180.0
        self.next_outcome = ManagedTxOutcome.ACCEPTED
        self.tot_error: OSError | None = None

    async def snapshot(self) -> ManagedTxProjection:
        self.calls.append("snapshot")
        return ManagedTxProjection(
            ManagedTxState(
                intent=ManagedTxIntent(ManagedTxIntentKind.TRANSMIT),
                release_plan=ReleasePlan.PTT_RELEASE,
                tx_started_at_monotonic=10.0,
                tot_deadline_monotonic=20.0,
            ),
            self.configured_tot_seconds,
            5.25,
            provider_generation=7,
        )

    def start_transmit_on_submission(
        self,
        *,
        ready: asyncio.Future[None],
        expires_at_monotonic: float,
    ) -> asyncio.Task[_Submission]:
        self.calls.append("transmit_on")
        submission = _Submission(self.next_outcome)
        self.submissions.append(submission)

        async def complete() -> _Submission:
            await ready
            return submission

        del expires_at_monotonic
        return asyncio.create_task(complete())

    async def submit_force_off(self, *, owed_only: bool = False) -> _Submission:
        self.calls.append("force_off")
        self.force_off_owed_only = owed_only
        submission = _Submission(self.next_outcome)
        self.submissions.append(submission)
        return submission

    async def set_tot_seconds(self, value: object) -> ManagedTxTotConfig:
        self.calls.append(("set_tot_seconds", value))
        if self.tot_error is not None:
            raise self.tot_error
        if value == "invalid":
            raise ValueError("invalid TOT")
        self.configured_tot_seconds = None if value in (None, 0) else float(value)
        return ManagedTxTotConfig(self.configured_tot_seconds)


def _server(
    authority: _Authority | None,
    *,
    read_only: bool = False,
) -> WebServer:
    server = WebServer(
        None,
        WebConfig(host="127.0.0.1", port=0, read_only=read_only),
    )
    if authority is not None:
        server._production_managed_tx_port = type(  # noqa: SLF001
            "_Port", (), {"authority": authority}
        )()
        server.command_queue.bind_connection_generation(lambda: "test-connection")

        async def enqueue_managed_positive_tx(
            *,
            ready: asyncio.Future[None],
            submission: asyncio.Task[_Submission],
            **_kwargs: object,
        ) -> _Submission:
            server.command_queue.put_ordered(
                None,
                positive_tx_ready=ready,
                positive_tx_submission=submission,
            )
            ready.set_result(None)
            return await submission

        server.enqueue_managed_positive_tx = enqueue_managed_positive_tx  # type: ignore[method-assign]
    return server


def _observe(server: WebServer, value: ObservedPtt) -> None:
    now = time.monotonic()
    server.command_state_store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=value,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=now,
            max_age=30.0,
        )
    )


@pytest.mark.asyncio
async def test_get_projects_one_authority_snapshot_and_separate_observation() -> None:
    authority = _Authority()
    server = _server(authority)
    _observe(server, ObservedPtt.OFF)
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "GET",
        "/api/v1/managed-transmit",
    )

    assert writer.status == 200
    managed = writer.payload["managedTransmit"]
    assert isinstance(managed, dict)
    tot = managed["tot"]
    assert isinstance(tot, dict)
    expires_at = tot["expiresAt"]
    assert isinstance(expires_at, str)
    assert managed == {
        "status": "available",
        "intent": {"kind": "transmit"},
        "releaseRequired": True,
        "lastError": None,
        "lastActuation": None,
        "abortErrors": [],
        "tot": {
            "configuredSeconds": 180.0,
            "active": True,
            "remainingMs": 5250,
            "expiresAt": expires_at,
        },
    }
    assert writer.payload["txObservation"] == {"observedPtt": "off"}
    assert authority.calls == ["snapshot"]


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", (ObservedPtt.OFF, ObservedPtt.ON))
async def test_transmit_on_returns_admission_without_observation_gating_or_settlement(
    observed: ObservedPtt,
) -> None:
    authority = _Authority()
    server = _server(authority)
    _observe(server, observed)
    reader, headers = _reader({"operation": "transmit_on"})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 202
    assert writer.payload == {
        "ok": True,
        "operation": "transmit_on",
        "result": "accepted",
    }
    assert authority.calls == ["transmit_on"]
    assert authority.submissions[0].settlement_waits == 0


@pytest.mark.asyncio
async def test_rejected_transmit_admission_maps_to_conflict() -> None:
    authority = _Authority()
    authority.next_outcome = ManagedTxOutcome.REJECTED
    server = _server(authority)
    reader, headers = _reader({"operation": "transmit_on"})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 409
    assert writer.payload == {
        "ok": False,
        "operation": "transmit_on",
        "result": "rejected",
        "code": "other",
    }
    assert authority.submissions[0].settlement_waits == 0


@pytest.mark.asyncio
async def test_force_off_is_unconditional_even_for_read_only_observed_rx() -> None:
    authority = _Authority()
    server = _server(authority, read_only=True)
    _observe(server, ObservedPtt.OFF)
    reader, headers = _reader({"operation": "force_off"})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 202
    assert authority.calls == ["force_off"]
    assert authority.submissions[0].settlement_waits == 0
    # The public command releases only what is owed (MOR-4927).
    assert authority.force_off_owed_only is True


@pytest.mark.asyncio
async def test_read_only_refuses_transmit_on_before_authority_admission() -> None:
    authority = _Authority()
    server = _server(authority, read_only=True)
    reader, headers = _reader({"operation": "transmit_on"})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 403
    assert authority.calls == []


@pytest.mark.asyncio
async def test_tot_update_round_trips_through_the_authority_snapshot() -> None:
    authority = _Authority()
    server = _server(authority)
    reader, headers = _reader({"configuredSeconds": 45})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "PUT",
        "/api/v1/managed-transmit/tot",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 200
    managed = writer.payload["managedTransmit"]
    assert isinstance(managed, dict)
    tot = managed["tot"]
    assert isinstance(tot, dict)
    assert tot["configuredSeconds"] == 45.0
    assert authority.calls == [("set_tot_seconds", 45), "snapshot"]


@pytest.mark.asyncio
async def test_tot_persistence_failure_returns_stable_json_error() -> None:
    authority = _Authority()
    authority.tot_error = OSError("disk full")
    server = _server(authority)
    reader, headers = _reader({"configuredSeconds": 45})
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "PUT",
        "/api/v1/managed-transmit/tot",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 500
    assert writer.payload == {
        "error": "managed_tx_config_error",
        "message": "Managed transmit TOT configuration could not be saved",
    }
    assert authority.calls == [("set_tot_seconds", 45)]


@pytest.mark.asyncio
async def test_managed_transmit_snapshot_rejects_head_instead_of_sending_json() -> None:
    authority = _Authority()
    server = _server(authority)
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "HEAD",
        "/api/v1/managed-transmit",
    )

    assert writer.status == 405
    assert writer.payload == {}
    assert authority.calls == []


@pytest.mark.asyncio
async def test_missing_composition_projects_unavailable_and_rejects_writes() -> None:
    server = _server(None)
    snapshot_writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        snapshot_writer,  # type: ignore[arg-type]
        "GET",
        "/api/v1/managed-transmit",
    )

    assert snapshot_writer.status == 200
    assert snapshot_writer.payload["managedTransmit"] == {
        "status": "unavailable",
        "reason": "authority_not_composed",
    }
    assert snapshot_writer.payload["txObservation"] == {"observedPtt": "unknown"}

    for path, method, payload in (
        ("/api/v1/managed-transmit/command", "POST", {"operation": "force_off"}),
        ("/api/v1/managed-transmit/tot", "PUT", {"configuredSeconds": 45}),
    ):
        reader, headers = _reader(payload)
        writer = _Writer()
        await server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            method,
            path,
            headers=headers,
            reader=reader,
        )
        assert writer.status == 503
        assert writer.payload["error"] == "managed_tx_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    (
        {"operation": "ptt_on"},
        {"operation": ["force_off"]},
        {"operation": "force_off", "observedPtt": "on"},
        {},
    ),
)
async def test_command_body_accepts_only_latched_transmit_and_force_off(
    payload: dict[str, object],
) -> None:
    authority = _Authority()
    server = _server(authority)
    reader, headers = _reader(payload)
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 400
    assert writer.payload["error"] == "invalid_request"
    assert authority.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    ["rx_confirmed", "no_evidence", "core_restart"],
)
async def test_force_off_reports_nothing_to_release_only_on_rx_evidence(
    evidence,
) -> None:
    """MOR-4927: the typed outcome is on THIS command's reply, never in the document.

    Only positive evidence (the lost binding last read a fresh radio OFF) and
    no debt make the public force_off skip its deferred release. Without it,
    including a Core that restarted with no radio, the release is queued.
    """
    from rigplane.runtime.managed_tx_authority import ManagedTxAuthority
    from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane
    from rigplane.runtime.managed_tx_fence import TxAbortFence
    from rigplane.runtime.managed_tx_state import ActuationResult

    actuated: list[object] = []

    class _Actuator:
        async def actuate(self, token, operation, *, is_current):
            actuated.append(operation)
            return ActuationResult.ACCEPTED

    class _Config:
        config = ManagedTxTotConfig(180.0)

    authority = ManagedTxAuthority(
        ManagedTxEffectLane(_Actuator()),
        _Config(),  # type: ignore[arg-type]
        TxAbortFence(),
        provider_generation=None if evidence == "core_restart" else 7,
    )
    try:
        if evidence != "core_restart":
            await authority.start_provider_unavailable(
                rx_confirmed=evidence == "rx_confirmed"
            )
        server = _server(authority)  # type: ignore[arg-type]
        reader, headers = _reader({"operation": "force_off"})
        writer = _Writer()
        await server._handle_http(  # noqa: SLF001
            writer,  # type: ignore[arg-type]
            "POST",
            "/api/v1/managed-transmit/command",
            headers=headers,
            reader=reader,
        )
        assert writer.status == 202
        reply = writer.payload
        document_writer = _Writer()
        await server._handle_http(  # noqa: SLF001
            document_writer,  # type: ignore[arg-type]
            "GET",
            "/api/v1/managed-transmit",
        )
        managed = document_writer.payload["managedTransmit"]
        assert isinstance(managed, dict)
        # The document keeps its exact pre-MOR-4927 shape for strict readers.
        assert set(managed) == {
            "status",
            "intent",
            "releaseRequired",
            "lastError",
            "lastActuation",
            "abortErrors",
            "tot",
        }
        if evidence == "rx_confirmed":
            assert reply == {
                "ok": True,
                "operation": "force_off",
                "result": "accepted",
                "forceOffOutcome": "nothing_to_release",
            }
            assert managed["releaseRequired"] is False
        else:
            assert reply == {"ok": True, "operation": "force_off", "result": "pending"}
            assert managed["releaseRequired"] is True
        await asyncio.gather(*tuple(authority._settlement_tasks))  # noqa: SLF001
        # A returning radio clears the evidence; the queued release reaches it.
        await authority.provider_available(8)
        assert not (await authority.snapshot()).state.release_required
        assert len(actuated) == (0 if evidence == "rx_confirmed" else 1)
        assert authority._rx_confirmed_at_loss is False  # noqa: SLF001
    finally:
        await authority.close()
