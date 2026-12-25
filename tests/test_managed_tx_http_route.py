"""HTTP ingress contracts for the composed managed-transmit authority."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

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
from test_web_command_batch_http import (
    _post_json,
    _radio,
)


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

    async def submit_force_off(self) -> _Submission:
        self.calls.append("force_off")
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
        "notice": None,
        "txReadback": "unsupported",
        "lastActuation": None,
        "abortErrors": [],
        "tot": {
            "configuredSeconds": 180.0,
            "active": True,
            "remainingMs": 5250,
            "expiresAt": expires_at,
        },
    }
    assert writer.payload["txObservation"] == {
        "observedPtt": "off",
    }
    assert writer.payload["managedTransmit"]["txReadback"] == "unsupported"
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
        "txReadback": "unsupported",
    }
    assert snapshot_writer.payload["txObservation"] == {
        "observedPtt": "unknown",
    }
    assert snapshot_writer.payload["managedTransmit"]["txReadback"] == "unsupported"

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


def _local_plain_server() -> WebServer:
    """Local-mode server with its real controller, a fake radio, no managed port."""
    radio = _radio()
    radio.send_civ_transaction = AsyncMock(
        return_value=SimpleNamespace(status="sent", frame=None, frame_bytes=None)
    )
    return WebServer(radio, WebConfig(host="127.0.0.1", port=0))


async def _grant_then_end_session(server: WebServer) -> str:
    """Grant a local controller session, then end it; return the dead key."""
    grant = server._controller.acquire("browser")  # noqa: SLF001
    key = grant["controller_key"]
    assert isinstance(key, str)
    server._controller.revoke()  # noqa: SLF001
    await server._controller.settle()  # noqa: SLF001
    return key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key_kind",
    ("ended", "unknown", "malformed"),
    ids=("ended-session-key", "unknown-well-formed-key", "malformed-key"),
)
async def test_dead_key_force_off_reaches_authority_like_no_key(
    key_kind: str,
) -> None:
    """A refused key still ends a transmission (MOR-6352).

    An ended session key — like an unknown well-formed or a malformed
    key — is refused by ``controller.credential``, yet a body that only
    ends the transmission is dispatched exactly as the same keyless
    request, with one ``submit_force_off`` on the authority.
    """
    authority = _Authority()
    server = _server(authority)
    if key_kind == "ended":
        key = await _grant_then_end_session(server)
    elif key_kind == "unknown":
        key = secrets.token_hex(32)
    else:
        key = "not-a-key"
    reader, headers = _reader({"operation": "force_off"})
    headers["x-rigplane-controller"] = key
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
        "operation": "force_off",
        "result": "accepted",
    }
    assert authority.calls == ["force_off"]


@pytest.mark.asyncio
async def test_dead_key_transmit_on_keeps_todays_refusal() -> None:
    """A dead key that would key the transmitter stays 403, byte for byte."""
    authority = _Authority()
    server = _server(authority)
    key = await _grant_then_end_session(server)
    reader, headers = _reader({"operation": "transmit_on"})
    headers["x-rigplane-controller"] = key
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 403
    assert writer.payload == {
        "error": "controller_invalid",
        "code": "controller_refused",
    }
    assert authority.calls == []


@pytest.mark.asyncio
async def test_dead_key_force_off_with_extra_key_keeps_refusal() -> None:
    """Only exactly ``{"operation": "force_off"}`` ends on a dead key."""
    authority = _Authority()
    server = _server(authority)
    key = await _grant_then_end_session(server)
    reader, headers = _reader({"operation": "force_off", "x": 1})
    headers["x-rigplane-controller"] = key
    writer = _Writer()

    await server._handle_http(  # noqa: SLF001
        writer,  # type: ignore[arg-type]
        "POST",
        "/api/v1/managed-transmit/command",
        headers=headers,
        reader=reader,
    )

    assert writer.status == 403
    assert writer.payload == {
        "error": "controller_invalid",
        "code": "controller_refused",
    }
    assert authority.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload"),
    (
        ("/api/v1/commands", {"name": "ptt_off", "params": {}}),
        ("/api/v1/commands", {"name": "ptt", "params": {"state": False}}),
    ),
    ids=("ptt-off", "ptt-state-false"),
)
async def test_dead_key_typed_end_matches_keyless_request(
    path: str, payload: dict[str, Any]
) -> None:
    """A dead key on a typed end reaches the handler like no key does."""
    server = _local_plain_server()
    try:
        key = await _grant_then_end_session(server)
        keyless = await _post_json(server, path, dict(payload))
        keyed = await _post_json(
            server, path, dict(payload), headers={"x-rigplane-controller": key}
        )
        assert keyless.response_status != 403
        assert keyed.response_status == keyless.response_status
        assert keyed.response_body == keyless.response_body
    finally:
        server._controller.revoke()  # noqa: SLF001
        await server._controller.settle()  # noqa: SLF001


@pytest.mark.asyncio
async def test_dead_key_end_only_batch_matches_keyless_request() -> None:
    """A dead key on an end-only batch reaches the handler like no key does."""
    server = _local_plain_server()
    payload = {
        "steps": [
            {"name": "ptt_off", "params": {}},
            {
                "type": "raw_civ_transaction",
                "command": 0x28,
                "sub": 0x00,
                "data": "00",
                "expect": "none",
            },
        ]
    }
    try:
        key = await _grant_then_end_session(server)
        keyless = await _post_json(server, "/api/v1/commands/batch", dict(payload))
        keyed = await _post_json(
            server,
            "/api/v1/commands/batch",
            dict(payload),
            headers={"x-rigplane-controller": key},
        )
        assert keyless.response_status != 403
        assert keyed.response_status == keyless.response_status
        assert keyed.response_body == keyless.response_body
    finally:
        server._controller.revoke()  # noqa: SLF001
        await server._controller.settle()  # noqa: SLF001


@pytest.mark.asyncio
async def test_dead_key_raw_end_frame_reaches_radio() -> None:
    """A dead key on a raw end frame executes, like the keyless request."""
    server = _local_plain_server()
    payload = {"command": 0x1C, "sub": 0x00, "data": "00", "expect": "none"}
    try:
        key = await _grant_then_end_session(server)
        keyless = await _post_json(
            server,
            "/api/v1/civ/transaction",
            dict(payload),
        )
        keyed = await _post_json(
            server,
            "/api/v1/civ/transaction",
            dict(payload),
            headers={"x-rigplane-controller": key},
        )
        assert keyless.response_status == 200
        assert keyed.response_status == 200
        assert keyed.response_body == keyless.response_body
        assert keyless.response_body["ok"] is True
        assert server._radio.send_civ_transaction.await_count == 2
        server._radio.send_civ_transaction.assert_awaited_with(
            0x1C,
            sub=0x00,
            data=b"\x00",
            expect="none",
            timeout=None,
        )
    finally:
        server._controller.revoke()  # noqa: SLF001
        await server._controller.settle()  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "payload"),
    (
        (
            "/api/v1/commands/batch",
            {
                "steps": [
                    {"name": "ptt_off", "params": {}},
                    {"name": "set_freq", "params": {"freq": 14_074_000}},
                ]
            },
        ),
        ("/api/v1/commands", {"name": "set_freq", "params": {"freq": 14_074_000}}),
        ("/api/v1/commands", {"name": "ptt_on", "params": {}}),
        ("/api/v1/civ/transaction", {"command": 0x03, "expect": "none"}),
    ),
    ids=("mixed-batch", "set-freq", "ptt-on", "freq-read"),
)
async def test_dead_key_non_end_body_keeps_credential_refusal(
    path: str, payload: dict[str, Any]
) -> None:
    """A dead key on anything but a transmission end stays 403, handler cold."""
    server = _local_plain_server()
    try:
        key = await _grant_then_end_session(server)
        writer = await _post_json(
            server, path, dict(payload), headers={"x-rigplane-controller": key}
        )
        assert writer.response_status == 403
        assert writer.response_body == {"error": "controller_invalid"}
        assert server.command_queue.drain() == []
        server._radio.send_civ_transaction.assert_not_awaited()
    finally:
        server._controller.revoke()  # noqa: SLF001
        await server._controller.settle()  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("with_key", (False, True), ids=("no-key", "live-key"))
async def test_gate_reads_no_body_for_live_key_or_no_key(
    with_key: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate never peeks the body for a live key or no key (MOR-6352)."""

    def _boom(
        headers: dict[str, str] | None,
        reader: Any,
        is_exempt: Any,
    ) -> Any:
        raise AssertionError("the gate must not read the body")

    monkeypatch.setattr("rigplane.web.web_routing._peek_http_body", _boom)
    server = _local_plain_server()
    try:
        headers = None
        if with_key:
            grant = server._controller.acquire("browser")  # noqa: SLF001
            live_key = grant["controller_key"]
            assert isinstance(live_key, str)
            headers = {"x-rigplane-controller": live_key}
        writer = await _post_json(
            server,
            "/api/v1/commands",
            {"name": "ptt_off", "params": {}},
            headers=headers,
        )
        # The typed ptt_off passes the gate; HTTP still refuses momentary
        # PTT without a stable WebSocket owner — read by the handler, not
        # the gate, so the exploding peek above never fires.
        assert writer.response_status == 409
        assert writer.response_body["ok"] is False
        assert writer.response_body["error"] == "unsupported_command"
    finally:
        server._controller.revoke()  # noqa: SLF001
        await server._controller.settle()  # noqa: SLF001
