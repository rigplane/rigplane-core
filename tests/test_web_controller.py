from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError
from unittest.mock import AsyncMock, Mock

import pytest
from test_managed_tx_authority import authority
from test_managed_tx_http_route import _reader
from test_managed_tx_web_projection import _GatePort
from test_rigctld_handler import make_mock_radio, set_cmd
from test_web_audio_tx_session import _SessionLanRadio, _pcm_tx_frame, _start_tx
from test_web_auth_compare_digest import _MemoryWriter

from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime.controller_authority import (
    ControllerError,
    decode_controller_heartbeat_trace,
)
from rigplane.runtime.managed_tx_authority import TxChannel
from rigplane.runtime.managed_tx_state import (
    ActuationResult,
    ManagedTxIntentKind,
    ManagedTxOutcome,
    ReleaseGivenUp,
)
from rigplane.testing.timing import VirtualClock
from rigplane.web import eibi as eibi_module
from rigplane.web import server as server_module
from rigplane.web.channel_attach import ClientChannelParams
from rigplane.web.eibi import EiBiProvider
from rigplane.web.handlers.audio import AudioHandler
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.server import WebConfig, WebServer, _HttpCommandExecutor
from rigplane_testkit.realtime_guard import analyze_source, read_baseline


def test_controller_tests_do_not_add_realtime_baseline_debt() -> None:
    path = Path(__file__).resolve()
    module = f"tests/{path.name}"
    baseline = {
        entry
        for entry in read_baseline(path.with_name("realtime_baseline.txt"))
        if entry.partition("::")[0] == module
    }
    clock_dependent = {
        f"{module}::{name}"
        for name, facts in analyze_source(path.read_text()).items()
        if facts.needs_conversion()
    }
    assert clock_dependent == baseline, {
        "new": sorted(clock_dependent - baseline),
        "stale": sorted(baseline - clock_dependent),
    }


class Writer(_MemoryWriter):
    peer = "127.0.0.1"

    def get_extra_info(self, *_args, **_kwargs):
        return (self.peer, 1)

    @property
    def status(self):
        return int(self.buffer.split(b" ", 2)[1])

    @property
    def payload(self):
        return json.loads(self.buffer.split(b"\r\n\r\n", 1)[1])


@pytest.fixture
async def station(monkeypatch):
    managed, *_ = authority()
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    server._production_managed_tx_port = _GatePort(managed)
    server._controller_installed = True
    server._controller_enforcement_ready = True
    clock = FreshnessClock(start=100.0)
    monkeypatch.setattr(server.command_state_store, "_freshness_clock", clock)
    server.command_state_store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=ObservedPtt.OFF,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=clock.now(),
            max_age=60,
        )
    )
    yield server, managed
    server._controller.revoke()
    await server._controller.settle()
    await managed.close()


async def request(server, method, path, body=None, key=None, peer="127.0.0.1"):
    writer = Writer()
    writer.peer = peer
    reader, headers = _reader(body) if body is not None else (None, {})
    if key is not None:
        headers["x-rigplane-controller"] = key
    await server._handle_http(writer, method, path, headers, reader)
    return writer


async def remote(server):
    await server._controller.set_mode("remote")
    grant = server._controller.acquire("pro")
    primary = server._controller.attach(grant["controller_key"], "primary", "native")
    server._controller.register_control(primary)
    return grant["controller_key"], primary


async def test_http_acquisition_is_atomic_anonymous_and_mode_is_local_only(station):
    server, _ = station
    status = await request(server, "GET", "/api/v1/controller")
    assert status.payload["protocol_version"] == 1
    assert status.payload["mode"] == "local"
    denied = await request(
        server, "POST", "/api/v1/controller/mode", {"mode": "remote"}, peer="100.64.0.1"
    )
    assert denied.status == 403
    server._controller_enforcement_ready = False
    refused = await request(
        server, "POST", "/api/v1/controller/mode", {"mode": "remote"}
    )
    assert refused.status == 503
    server._controller_enforcement_ready = True
    armed = await request(server, "POST", "/api/v1/controller/mode", {"mode": "remote"})
    assert armed.status == 200
    winners = await asyncio.gather(
        *(
            request(server, "POST", "/api/v1/controller", {"kind": kind})
            for kind in ("browser", "pro")
        )
    )
    assert sorted(item.status for item in winners) == [201, 409]
    key = next(item.payload["controller_key"] for item in winners if item.status == 201)
    assert len(key) == 64
    status = await request(server, "GET", "/api/v1/controller")
    assert key not in repr(status.payload)
    assert set(status.payload) == {
        "protocol_version",
        "mode",
        "ptt_style",
        "state",
        "generation",
        "ttl_ms",
        "heartbeat_ms",
        "remaining_ms",
        "heartbeat_trace",
    }
    released = await request(server, "DELETE", "/api/v1/controller", key=key)
    assert released.payload["state"] == "idle"


@pytest.mark.timeout(5)
async def test_http_controller_status_reports_live_and_ended_heartbeat_trace(
    station, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    server, _ = station
    monkeypatch.setattr(server._controller, "_clock", virtual_clock)
    path = "/api/v1/controller"
    opened = await request(server, "POST", path, {"kind": "pro"})
    key = opened.payload["controller_key"]
    generation = opened.payload["generation"]
    assert "heartbeat_trace" not in opened.payload
    primary = server._controller.attach(key, "primary", "native")
    server._controller.heartbeat(primary)
    virtual_clock.advance(2)
    server._controller.heartbeat(primary)

    live = await request(server, "GET", path, key=key)
    assert live.status == 200
    assert decode_controller_heartbeat_trace(live.payload) == {
        "active": {
            "generation": generation,
            "handled_heartbeat_gaps_ms": [2000],
            "last_heartbeat_age_ms": 0,
        },
        "recent_lapses": [],
    }
    keyless = await request(server, "GET", path)
    assert keyless.payload["heartbeat_trace"]["active"] is None

    virtual_clock.advance(6)
    refused = await request(server, "GET", path, key=key)
    assert refused.status == 403
    assert refused.payload == {"error": "controller_invalid"}
    ended = await request(server, "GET", path)
    assert ended.status == 200
    assert decode_controller_heartbeat_trace(ended.payload) == {
        "active": None,
        "recent_lapses": [
            {
                "generation": generation,
                "handled_heartbeat_gaps_ms": [2000],
                "last_heartbeat_age_ms": 6000,
                "reason": "expired",
            },
        ],
    }
    assert key not in repr(ended.payload)


@pytest.mark.parametrize("path", ["/api/v1/ws", "/api/v1/audio", "/api/v1/scope"])
@pytest.mark.parametrize("bad", ["missing", "wrong", "duplicate"])
async def test_all_ws_channels_refuse_unclaimed_or_ambiguous_keys(station, path, bad):
    server, _ = station
    key, _ = await remote(server)
    headers = {"sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ=="}
    if bad != "missing":
        protocol = "rigplane-controller-v1." + ("0" * 64 if bad == "wrong" else key)
        headers["sec-websocket-protocol"] = (
            protocol if bad == "wrong" else protocol + "," + protocol
        )
    writer = Writer()
    await server._handle_websocket(asyncio.StreamReader(), writer, path, headers)
    assert writer.status == 403
    assert key not in writer.payload.values()
    assert server._controller.status()["state"] == "held"


@pytest.mark.parametrize("path", ["/api/v1/audio", "/api/v1/scope"])
async def test_expired_session_media_upgrade_refusal_carries_code_and_is_logged(
    station, path, caplog
):
    """MOR-5728: a media upgrade with a session key Core forgot (the 6 s
    heartbeat TTL fired) is refused with the closed ``controller_invalid``
    code — never the key — and logged once, so the station's support report
    carries the refusal the page itself cannot see."""
    server, _ = station
    granted = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    assert granted.status == 201
    key = granted.payload["controller_key"]
    owner = server._controller.credential(key).tx_owner
    assert owner is not None
    server._controller._end_session(owner)  # the session TTL expiring
    headers = {
        "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
        "sec-websocket-protocol": f"rigplane-controller-v1.{key}",
    }
    writer = Writer()
    with caplog.at_level(logging.WARNING, logger="rigplane.web.server"):
        await server._handle_websocket(asyncio.StreamReader(), writer, path, headers)
    assert writer.status == 403
    assert writer.payload == {"error": "controller_invalid"}
    assert key not in writer.buffer.decode()
    refusal = [
        record
        for record in caplog.records
        if "controller_invalid" in record.message and path in record.message
    ]
    assert len(refusal) == 1
    assert key not in refusal[0].message


@pytest.mark.parametrize("mode", ["local", "remote"])
@pytest.mark.parametrize("path", ["/api/v1/audio", "/api/v1/scope"])
async def test_reauth_controller_and_media_documents(station, monkeypatch, mode, path):
    wire = json.loads(
        (Path(__file__).parent / "fixtures/host-api-v3-wire.json").read_text()
    )
    server, _ = station
    if mode == "remote":
        await server._controller.set_mode("remote")
    document = wire["controllerGrantRemote" if mode == "remote" else "controllerGrant"]
    monkeypatch.setattr(
        "rigplane.runtime.controller_authority.secrets.token_hex",
        lambda _size: document["controller_key"],
    )
    granted = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    assert granted.status == 201
    assert granted.payload == document
    key = granted.payload["controller_key"]
    protocol = f"rigplane-controller-v1.{key}"
    primary = server._resolve_client_ticket(
        ClientChannelParams.from_ws(None, [protocol], "/api/v1/ws"), "control"
    )
    assert primary is not None and primary.primary
    server._controller.register_control(primary)
    ticket = server._resolve_client_ticket(
        ClientChannelParams.from_ws(None, [protocol], path), path.rsplit("/", 1)[1]
    )
    assert ticket is not None and not ticket.primary
    server._controller.validate(ticket)
    if mode == "remote":
        busy = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
        assert (busy.status, busy.payload) == (409, wire["controllerBusyRefusal"])
        server._controller.revoke()
    else:
        assert primary.tx_owner is not None
        server._controller._end_session(primary.tx_owner)
    await server._controller.settle()
    writer = Writer()
    await server._handle_websocket(
        asyncio.StreamReader(),
        writer,
        path,
        {
            "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
            "sec-websocket-protocol": protocol,
        },
    )
    assert (writer.status, writer.payload) == (403, wire["controllerInvalidRefusal"])
    # MOR-5837: the read a page probes its stored grant with answers the same
    # refusal for the forgotten key in both modes. The status read validates a
    # presented key: the generation it reports is no proof of that key.
    stale = await request(
        server,
        "GET",
        "/api/v1/controller" if mode == "remote" else "/api/v1/managed-transmit",
        key=key,
    )
    assert (stale.status, stale.payload) == (403, wire["controllerInvalidRefusal"])
    if mode == "remote":
        # MOR-5768: a remote station checks no key on this read, so the page
        # cannot probe its grant with it.
        served = await request(server, "GET", "/api/v1/managed-transmit", key=key)
        assert served.status == 200
    monkeypatch.setattr(
        "rigplane.runtime.controller_authority.secrets.token_hex",
        lambda size: "b" * (size * 2),
    )
    fresh = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    assert fresh.status == 201
    assert fresh.payload["controller_key"] == "b" * 64
    assert fresh.payload["ttl_ms"] == document["ttl_ms"] == 6000
    assert fresh.payload["heartbeat_ms"] == document["heartbeat_ms"] == 2000
    fresh_protocol = "rigplane-controller-v1." + fresh.payload["controller_key"]
    fresh_primary = server._resolve_client_ticket(
        ClientChannelParams.from_ws(None, [fresh_protocol], "/api/v1/ws"), "control"
    )
    assert fresh_primary is not None
    server._controller.register_control(fresh_primary)
    fresh_media = server._resolve_client_ticket(
        ClientChannelParams.from_ws(None, [fresh_protocol], path),
        path.rsplit("/", 1)[1],
    )
    assert fresh_media is not None
    server._controller.validate(fresh_media)
    if mode == "local":
        retried = await request(
            server,
            "GET",
            "/api/v1/managed-transmit",
            key=fresh.payload["controller_key"],
        )
        assert retried.status == 200
    held = await request(
        server, "GET", "/api/v1/controller", key=fresh.payload["controller_key"]
    )
    assert (held.status, held.payload["generation"]) == (
        200,
        fresh.payload["generation"],
    )


@pytest.mark.parametrize("mode", ["local", "remote"])
async def test_status_read_refuses_a_stale_key_at_the_same_generation(
    station, monkeypatch, mode
):
    """MOR-5837: before a page re-sends a stored grant on an upgrade it probes
    the key through ``GET /api/v1/controller``. The generation that read reports
    is no proof of the key: a local session's generation is the station-wide
    counter, and after a restart the counter starts over, so a different key can
    carry the number the page remembers. Only validating the presented key
    refuses the stale one."""
    wire = json.loads(
        (Path(__file__).parent / "fixtures/host-api-v3-wire.json").read_text()
    )
    server, _ = station
    if mode == "remote":
        await server._controller.set_mode("remote")
    first = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    assert first.status == 201
    stale, generation = first.payload["controller_key"], first.payload["generation"]
    held = await request(server, "GET", "/api/v1/controller", key=stale)
    assert (held.status, held.payload["generation"]) == (200, generation)
    # The station lets that session go and issues the same generation number to a
    # different key: a restart starts the counter over. A remote claim advances
    # the counter, so it is wound back by one; a local session is issued at the
    # station's current number and needs no winding.
    if mode == "remote":
        server._controller.revoke()
    else:
        server._controller._end_session(server._controller.credential(stale).tx_owner)
    await server._controller.settle()
    if mode == "remote":
        monkeypatch.setattr(server._controller, "generation", generation - 1)
    fresh = await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    assert (fresh.status, fresh.payload["generation"]) == (201, generation)
    assert fresh.payload["controller_key"] != stale
    refused = await request(server, "GET", "/api/v1/controller", key=stale)
    assert (refused.status, refused.payload) == (403, wire["controllerInvalidRefusal"])
    assert stale not in refused.buffer.decode()
    live = await request(
        server, "GET", "/api/v1/controller", key=fresh.payload["controller_key"]
    )
    assert (live.status, live.payload["generation"]) == (200, generation)
    # A keyless read still reports the mode to a page that holds no key yet.
    assert (await request(server, "GET", "/api/v1/controller")).status == 200


@pytest.mark.parametrize("path", ["/api/v1/audio", "/api/v1/scope"])
async def test_media_upgrade_refusals_are_throttled_in_the_log(station, path, caplog):
    """MOR-5728: a client stuck re-opening a refused channel cannot flood the
    log the support report bundles — refusals inside the window are counted,
    matching the Host/Origin refusal throttle (MOR-2880)."""
    server, _ = station
    headers = {
        "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
        "sec-websocket-protocol": "rigplane-controller-v1." + "0" * 64,
    }
    with caplog.at_level(logging.WARNING, logger="rigplane.web.server"):
        for _ in range(3):
            writer = Writer()
            await server._handle_websocket(
                asyncio.StreamReader(), writer, path, headers
            )
            assert writer.status == 403
    refusals = [r for r in caplog.records if "websocket upgrade" in r.message]
    assert len(refusals) == 1


@pytest.mark.parametrize(
    "path,name",
    [
        ("/api/v1/ws", "ControlHandler"),
        ("/api/v1/audio", "AudioHandler"),
        ("/api/v1/scope", "ScopeHandler"),
    ],
)
async def test_grouped_ws_echoes_only_valid_protocol_and_binds_currency(
    station, monkeypatch, path, name
):
    server, _ = station
    key, _ = await remote(server)
    captured = []

    class Handler:
        def __init__(self, *_args, **_kwargs):
            pass

        async def run(self):
            captured.append(server._controller.capture())

    monkeypatch.setattr(server_module, name, Handler)
    writer = Writer()
    await server._handle_websocket(
        asyncio.StreamReader(),
        writer,
        path,
        {
            "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
            "sec-websocket-protocol": "unused,rigplane-controller-v1." + key,
        },
        {"controller_role": ["auxiliary"]},
    )
    assert writer.status == 101
    assert (
        b"Sec-WebSocket-Protocol: rigplane-controller-v1." + key.encode()
        in writer.buffer
    )
    assert b"Sec-WebSocket-Protocol: unused" not in writer.buffer
    assert captured[0].remote and not captured[0].primary
    assert not server._controller_handler_tasks


async def test_mutable_http_admin_and_raw_transactions_cannot_bypass_lease(station):
    server, _ = station
    key, primary = await remote(server)
    for path in ("/api/v1/commands", "/api/v1/commands/batch", "/api/v1/radio/connect"):
        assert (await request(server, "POST", path, {})).status == 403
    assert (
        await request(
            server, "PUT", "/api/v1/managed-transmit/tot", {"seconds": 30}, key
        )
    ).status == 403
    assert (await request(server, "GET", "/api/v1/state")).status == 200
    radio = SimpleNamespace(send_civ_transaction=AsyncMock())
    server._radio = radio
    with (
        server._controller.bind(primary),
        pytest.raises(ControllerError, match="controller_tx_unsupported"),
    ):
        await _HttpCommandExecutor(server).execute(
            CommandIntent("raw-test", "raw_civ_transaction", {}, "http")
        )
    radio.send_civ_transaction.assert_not_awaited()


@pytest.mark.parametrize("body_kind", ["missing", "oversize"])
async def test_remote_commands_with_live_key_are_answered_by_the_handler(
    station, body_kind
):
    """MOR-6352: a credentialed commands POST with no usable body is not 403.

    With no body — or a content-length over the cap — the gate has no
    bytes to classify, so it keeps the original reader and goes on to
    the credential check like main does. The live key passes, and the
    handler answers with its own error instead of controller_local_required.
    """
    server, _ = station
    key, _ = await remote(server)
    if body_kind == "missing":
        response = await request(
            server, "POST", "/api/v1/commands/batch", None, key=key
        )
    else:
        reader = asyncio.StreamReader()
        reader.feed_data(b"{}")
        reader.feed_eof()
        response = Writer()
        await server._handle_http(
            response,
            "POST",
            "/api/v1/commands/batch",
            {"content-length": str(257 * 1024), "x-rigplane-controller": key},
            reader,
        )
    assert response.status == {"missing": 400, "oversize": 413}[body_kind]
    assert (
        response.payload
        == {
            "missing": {
                "error": "missing_body",
                "message": "JSON request body required",
            },
            "oversize": {"error": "request_too_large"},
        }[body_kind]
    )


@pytest.fixture
def eibi_catalogue(station, tmp_path, monkeypatch):
    server, _ = station
    raw = b"6070;0000-2400;;D;Test Station;E;Eu;;0\n"
    download = Mock(return_value=raw)
    monkeypatch.setattr("rigplane.web.eibi._download_url", download)
    cache = tmp_path / "catalogue"
    server._eibi = EiBiProvider(cache_dir=cache)
    return cache, raw, download


@pytest.mark.parametrize("mode", ["remote", "local"])
async def test_eibi_refresh_writes_catalogue_cache_for_current_controller(
    station, eibi_catalogue, mode
):
    server, _ = station
    cache, raw, download = eibi_catalogue
    key = (await remote(server))[0] if mode == "remote" else None
    response = await request(
        server, "POST", "/api/v1/eibi/fetch", {"force": False}, key=key
    )
    assert response.status == 200
    assert response.payload["status"] == "ok"
    assert response.payload["station_count"] == 1
    download.assert_called_once()
    assert (cache / "eibi.csv").read_bytes() == raw
    assert json.loads((cache / "eibi-meta.json").read_text())["size_bytes"] == len(raw)
    stations = await request(server, "GET", "/api/v1/eibi/stations")
    assert stations.status == 200
    assert stations.payload["stations"][0]["station"] == "Test Station"
    assert server.command_queue.drain() == []


async def test_eibi_identify_route_matches_the_channel_only(station, eibi_catalogue):
    server, _ = station
    await request(server, "POST", "/api/v1/eibi/fetch", {"force": False})

    async def identify(**query):
        writer = Writer()
        await server._handle_http(
            writer,
            "GET",
            "/api/v1/eibi/identify",
            {},
            None,
            {name: [str(value)] for name, value in query.items()},
        )
        return [entry["station"] for entry in writer.payload["stations"]]

    assert await identify(freq=6_070_000) == ["Test Station"]
    assert await identify(freq=6_074_000) == []
    # A caller that names its own tolerance keeps it.
    assert await identify(freq=6_074_000, tolerance=5_000) == ["Test Station"]


async def test_eibi_refresh_exception_is_typed_and_logged(
    station, eibi_catalogue, monkeypatch, caplog
):
    server, _ = station
    key, _ = await remote(server)
    detail = "private cache path /internal/catalogue"
    fetch = AsyncMock(side_effect=OSError(detail))
    monkeypatch.setattr(server._eibi, "fetch", fetch)
    response = await request(server, "POST", "/api/v1/eibi/fetch", {}, key=key)
    assert response.status == 500
    assert response.payload == {"error": "eibi_fetch_failed"}
    assert detail in caplog.text
    fetch.assert_awaited_once_with(force=False)


async def test_eibi_refresh_upstream_failure_is_typed_and_logged(
    station, eibi_catalogue, caplog
):
    server, _ = station
    cache, _, download = eibi_catalogue
    key, _ = await remote(server)
    detail = "private upstream failure detail"
    download.side_effect = URLError(detail)
    response = await request(server, "POST", "/api/v1/eibi/fetch", {}, key=key)
    assert response.status == 502
    assert response.payload == {
        "error": "eibi_fetch_failed",
        "status": "fetch_failed",
    }
    assert detail in caplog.text
    assert download.call_count == 2
    assert not (cache / "eibi.csv").exists()


@pytest.mark.parametrize("size", [31, 32, 33])
def test_eibi_download_is_bounded_and_closes_response(monkeypatch, size):
    monkeypatch.setattr(eibi_module, "_MAX_DOWNLOAD_BYTES", 32)
    response = io.BytesIO(b"x" * size)
    read = Mock(wraps=response.read)
    monkeypatch.setattr(response, "read", read)
    open_url = Mock(return_value=response)
    monkeypatch.setattr(eibi_module, "urlopen", open_url)
    if size <= 32:
        assert eibi_module._download_url("http://www.eibispace.de/dx/test.csv") == (
            b"x" * size
        )
    else:
        with pytest.raises(ValueError, match="EiBi download exceeds size limit"):
            eibi_module._download_url("http://www.eibispace.de/dx/test.csv")
    read.assert_called_once_with(33)
    assert response.closed
    assert open_url.call_args.kwargs == {"timeout": eibi_module._FETCH_TIMEOUT}


async def test_eibi_oversized_download_leaves_cache_and_catalogue_unchanged(
    station, tmp_path, monkeypatch
):
    server, _ = station
    cache = tmp_path / "catalogue"
    server._eibi = EiBiProvider(cache_dir=cache)
    monkeypatch.setattr(eibi_module, "_MAX_DOWNLOAD_BYTES", 32)
    response = io.BytesIO(b"x" * 33)
    monkeypatch.setattr(eibi_module, "urlopen", Mock(return_value=response))
    key, _ = await remote(server)
    result = await request(server, "POST", "/api/v1/eibi/fetch", {}, key=key)
    assert result.status == 500
    assert result.payload == {"error": "eibi_fetch_failed"}
    assert response.closed
    assert not (cache / "eibi.csv").exists()
    assert not (cache / "eibi-meta.json").exists()
    assert not server._eibi.loaded
    assert server._eibi.station_count == 0


@pytest.mark.parametrize("credential", ["missing", "wrong", "revoked"])
async def test_remote_eibi_refresh_requires_current_controller_credential(
    station, eibi_catalogue, credential
):
    server, _ = station
    cache, _, download = eibi_catalogue
    key, _ = await remote(server)
    if credential == "missing":
        key = None
    elif credential == "wrong":
        key = "0" * 64
    else:
        server._controller.revoke()
        await server._controller.settle()
    response = await request(
        server, "POST", "/api/v1/eibi/fetch", {"force": True}, key=key
    )
    assert response.status == 403
    assert response.payload == {"error": "controller_invalid"}
    download.assert_not_called()
    assert not (cache / "eibi.csv").exists()
    assert not (cache / "eibi-meta.json").exists()


@pytest.mark.parametrize("credential", ["missing", "current"])
async def test_remote_band_plan_config_remains_local_only(station, credential):
    server, _ = station
    key, _ = await remote(server)
    before = await request(server, "GET", "/api/v1/band-plan/config")
    assert before.status == 200
    response = await request(
        server,
        "POST",
        "/api/v1/band-plan/config",
        {"region": "IARU-R1"},
        key=key if credential == "current" else None,
    )
    assert response.status == 403
    assert response.payload == {"error": "controller_local_required"}
    after = await request(server, "GET", "/api/v1/band-plan/config")
    assert after.status == 200
    assert after.payload == before.payload


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
async def test_remote_eibi_refresh_admission_is_post_only(station, method):
    server, _ = station
    key, _ = await remote(server)
    response = await request(server, method, "/api/v1/eibi/fetch", {}, key=key)
    assert response.status == 403
    assert response.payload == {"error": "controller_local_required"}


@pytest.mark.parametrize(
    "name,params",
    [
        ("send_civ", {}),
        ("send_cw_text", {"text": "test"}),
        ("set_vox", {"on": True}),
        ("set_break_in", {"mode": 2}),
        ("set_tuner_status", {"value": 2}),
    ],
)
async def test_remote_unsupported_tx_is_rejected_before_enqueue(station, name, params):
    server, _ = station
    _, primary = await remote(server)
    radio = SimpleNamespace(_controller_authority=server._controller)
    handler = ControlHandler(
        SimpleNamespace(outbound_progress=0), radio, "test", "IC-7610", server=server
    )
    with server._controller.bind(primary), pytest.raises(ControllerError):
        await handler._enqueue_command(name, params)
    assert server.command_queue.drain() == []


async def test_remote_blocks_local_rigctld_but_preserves_safety_off(station):
    server, _ = station
    await remote(server)
    radio = make_mock_radio()
    radio._controller_authority = server._controller
    handler = RigctldHandler(radio, RigctldConfig())
    response = await handler.execute(set_cmd("set_freq", "14074000"))
    assert response.error == HamlibError.EACCESS
    radio.set_frequency.assert_not_awaited()
    await handler.execute(set_cmd("set_ptt", "0"))
    radio.set_ptt.assert_awaited_once_with(False)


def audio_handler(server, radio, ticket, *, track=None):
    source = object()
    return AudioHandler(
        SimpleNamespace(send_text=AsyncMock(), send_binary=AsyncMock()),
        radio,
        None,
        tx_gate=lambda: server._controller_audio_gate(ticket, source),
        controller=server._controller,
        controller_ticket=ticket,
        controller_audio_source=source,
        controller_audio_loss=server._controller_audio_loss,
        controller_track_stop=track or server._controller_track_audio_stop,
        managed_tx_authority=server._managed_tx_authority(),
    )


async def test_audio_requires_matching_actual_ptt_owner_and_one_writer(station):
    server, managed = station
    key, primary = await remote(server)
    ticket = server._controller.attach(key, "auxiliary", "audio")
    radio = _SessionLanRadio()
    handler = audio_handler(server, radio, ticket)
    other = audio_handler(server, radio, ticket)
    await _start_tx(handler)
    await _start_tx(other)
    assert handler._tx_active and not other._tx_active
    await handler._handle_tx_audio(_pcm_tx_frame(b"before-key"))
    assert radio.pushed == []
    with server._controller.bind(primary):
        assert await managed.ptt_down("native") is ManagedTxOutcome.ACCEPTED
    await handler._handle_tx_audio(_pcm_tx_frame(b"current"))
    assert radio.pushed == [b"current"]
    await managed.ptt_up("native")
    aux = server._controller.attach(key, "auxiliary", "frontend")
    server._controller.register_control(aux)
    with server._controller.bind(aux):
        await managed.ptt_down("frontend")
    await handler._handle_tx_audio(_pcm_tx_frame(b"wrong-source"))
    assert radio.pushed == [b"current"]
    await handler._stop_tx(reason="disconnect")
    assert (await managed.snapshot()).state.intent.kind.value == "rx"


async def _start_tx_mic(handler):
    await handler._handle_control(
        {"type": "audio_start", "direction": "tx", "source": "microphone"}
    )


def _set_observed_ptt(server, value):
    store = server.command_state_store
    store.apply_current(
        Observation(
            path=OBSERVED_PTT_PATH,
            value=value,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=store._freshness_clock.now(),
            max_age=60,
        )
    )


def _session_key(server):
    """An open local session: key plus its primary (the page's control)."""
    key = server._controller.acquire("pro")["controller_key"]
    return key, server._controller.attach(key, "primary", "page")


def _audio_on_socket(server, radio, key):
    """A new audio handler for a (possibly returned) socket, as production opens."""
    ticket = server._controller.attach(key, "auxiliary", "audio")
    return audio_handler(server, radio, ticket)


async def _page_down(managed, controller, primary, owner):
    with controller.bind(primary):
        assert await managed.ptt_down(owner) is ManagedTxOutcome.ACCEPTED


async def _page_up(managed, owner):
    assert await managed.ptt_up(owner) is ManagedTxOutcome.ACCEPTED


async def _cat_down(managed, controller, primary, owner):
    """Key the same owner through a real CAT channel (MOR-7091)."""
    with controller.bind(primary):
        submission = await managed.start_ptt_submission(
            True, owner, channel=TxChannel(owner, cat=True)
        )
    await submission.wait_settlement()
    assert submission.outcome is ManagedTxOutcome.ACCEPTED


async def test_mor7091_page_mic_stays_off_cat_key(station):
    """Held button, cut, recovery: the page mic never feeds a CAT key."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    handler = _audio_on_socket(server, radio, key)
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-held"))
    assert radio.pushed == [b"page-held"]
    await _page_up(managed, owner)
    await _cat_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-under-cat"))
    assert radio.pushed == [b"page-held"]
    await handler._stop_tx(reason="socket lost")
    resumed = _audio_on_socket(server, radio, key)
    await _start_tx_mic(resumed)
    await resumed._handle_tx_audio(_pcm_tx_frame(b"page-late"))
    assert radio.pushed == [b"page-held"]
    await resumed._stop_tx(reason="disconnect")
    await _page_up(managed, owner)
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-again"))
    assert radio.pushed == [b"page-held", b"page-again"]
    await handler._stop_tx(reason="disconnect")
    await _page_up(managed, owner)


async def test_mor7091_remote_page_mic_stays_off_cat_key(station):
    """The same order in the exclusive remote mode with a CAT channel."""
    server, managed = station
    key, primary = await remote(server)
    radio = _SessionLanRadio()
    handler = audio_handler(
        server, radio, server._controller.attach(key, "auxiliary", "audio")
    )
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, "native")
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-held"))
    assert radio.pushed == [b"page-held"]
    await _page_up(managed, "native")
    await _cat_down(managed, server._controller, primary, "native")
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-under-cat"))
    assert radio.pushed == [b"page-held"]
    # The old socket is left alone: stopping it would fence-release this
    # same-owner key. Only its stale audio claim is dropped so the new
    # socket can claim.
    server._controller.release_audio(
        handler._controller_ticket, handler._controller_audio_source
    )
    resumed = audio_handler(
        server, radio, server._controller.attach(key, "auxiliary", "audio")
    )
    await _start_tx_mic(resumed)
    await resumed._handle_tx_audio(_pcm_tx_frame(b"page-late"))
    assert radio.pushed == [b"page-held"]
    await _page_up(managed, "native")
    await handler._stop_tx(reason="socket lost")
    await resumed._stop_tx(reason="disconnect")
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, "native")
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-again"))
    assert radio.pushed == [b"page-held", b"page-again"]
    await handler._stop_tx(reason="disconnect")
    await _page_up(managed, "native")


async def test_mor7091_late_mic_start_during_cat_key_feeds_nothing(station):
    """A page start arriving while a CAT key is on feeds nothing."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    old = _audio_on_socket(server, radio, key)
    await _start_tx_mic(old)
    await _cat_down(managed, server._controller, primary, owner)
    await old._handle_tx_audio(_pcm_tx_frame(b"old-before-cat"))
    assert radio.pushed == []
    late = _audio_on_socket(server, radio, key)
    await _start_tx_mic(late)
    await late._handle_tx_audio(_pcm_tx_frame(b"late-during-cat"))
    assert radio.pushed == []
    await old._stop_tx(reason="disconnect")
    await _page_up(managed, owner)
    await _page_down(managed, server._controller, primary, owner)
    await late._handle_tx_audio(_pcm_tx_frame(b"late-on-own-key"))
    assert radio.pushed == [b"late-on-own-key"]
    await late._stop_tx(reason="disconnect")
    await _page_up(managed, owner)


async def test_mor7091_cat_release_tail_blocks_mic_until_settled(station):
    """After the CAT key ends the radio may still report transmit."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    handler = _audio_on_socket(server, radio, key)
    await _start_tx_mic(handler)
    await _cat_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"under-cat"))
    assert radio.pushed == []
    gate = managed._lane.block_next()
    release = await managed.submit_ptt(False, owner)
    assert release.outcome is ManagedTxOutcome.ACCEPTED
    _set_observed_ptt(server, ObservedPtt.ON)
    assert (await managed.snapshot()).state.release_required
    assert await handler._tx_gate() is True
    await handler._handle_tx_audio(_pcm_tx_frame(b"tail-under-owed-release"))
    assert radio.pushed == []
    gate.set()
    await release.wait_settlement()
    assert not (await managed.snapshot()).state.release_required
    _set_observed_ptt(server, ObservedPtt.OFF)
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-again"))
    assert radio.pushed == [b"page-again"]
    await handler._stop_tx(reason="disconnect")
    await _page_up(managed, owner)


async def test_mor7091_given_up_cat_release_still_blocks_page_mic(station):
    """A CAT release the station gave up on still blocks the page mic."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    handler = _audio_on_socket(server, radio, key)
    await _start_tx_mic(handler)
    await _cat_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"under-cat"))
    assert radio.pushed == []
    managed._lane.results.append(ActuationResult.UNCERTAIN)
    release = await managed.submit_ptt(False, owner)
    assert release.outcome is ManagedTxOutcome.ACCEPTED
    await release.wait_settlement()
    assert (await managed.snapshot()).state.release_required
    async with managed._lock:
        given_up = managed._reduce_locked(ReleaseGivenUp())  # noqa: SLF001
    assert given_up.outcome is ManagedTxOutcome.APPLIED
    assert not (await managed.snapshot()).state.release_required
    assert managed.microphone_may_feed_nowait() is False
    _set_observed_ptt(server, ObservedPtt.ON)
    assert await handler._tx_gate() is True
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-after-give-up"))
    assert radio.pushed == []
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"page-on-own-key"))
    assert radio.pushed == [b"page-on-own-key"]
    await handler._stop_tx(reason="disconnect")
    await _page_up(managed, owner)


async def test_mor7091_unmarked_stream_feeds_cat_key(station):
    """The unmarked cable-bridge stream keeps feeding a CAT key."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    marked = _audio_on_socket(server, radio, key)
    await _start_tx_mic(marked)
    plain = _audio_on_socket(server, radio, key)
    await _start_tx(plain)
    assert marked._tx_from_mic and not plain._tx_from_mic
    await _cat_down(managed, server._controller, primary, owner)
    await marked._handle_tx_audio(_pcm_tx_frame(b"marked-under-cat"))
    await plain._handle_tx_audio(_pcm_tx_frame(b"bridge-under-cat"))
    assert radio.pushed == [b"bridge-under-cat"]
    await marked._stop_tx(reason="disconnect")
    await plain._stop_tx(reason="disconnect")
    await _page_up(managed, owner)


async def test_mor7091_inflight_frame_withheld_when_cat_takes_over(
    station, monkeypatch
):
    """A frame already pushing when the CAT key takes over never reaches the radio."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    handler = _audio_on_socket(server, radio, key)
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"first"))
    assert radio.pushed == [b"first"]
    entered, release = asyncio.Event(), asyncio.Event()
    converge = radio.audio_session._converge_for_push

    async def delayed_converge():
        entered.set()
        await release.wait()
        await converge()

    monkeypatch.setattr(radio.audio_session, "_converge_for_push", delayed_converge)
    frame = asyncio.create_task(handler._handle_tx_audio(_pcm_tx_frame(b"inflight")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await _page_up(managed, owner)
        await _cat_down(managed, server._controller, primary, owner)
        release.set()
        await asyncio.wait_for(frame, 2)
        assert radio.pushed == [b"first"]
    finally:
        release.set()
        await asyncio.gather(frame, return_exceptions=True)
        await handler._stop_tx(reason="proof cleanup")
        await managed.ptt_up(owner)


async def test_mor7091_parked_marked_frame_withheld_after_force_off(
    station, monkeypatch
):
    """A marked frame parked in the push path never survives a force-off."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    handler = _audio_on_socket(server, radio, key)
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"first"))
    assert radio.pushed == [b"first"]
    entered, release = asyncio.Event(), asyncio.Event()
    converge = radio.audio_session._converge_for_push

    async def delayed_converge():
        entered.set()
        await release.wait()
        await converge()

    monkeypatch.setattr(radio.audio_session, "_converge_for_push", delayed_converge)
    frame = asyncio.create_task(handler._handle_tx_audio(_pcm_tx_frame(b"parked")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
        assert managed.microphone_may_feed_nowait() is False
        _set_observed_ptt(server, ObservedPtt.ON)
        assert await handler._tx_gate() is True
        release.set()
        await asyncio.wait_for(frame, 2)
        assert radio.pushed == [b"first"]
    finally:
        release.set()
        await asyncio.gather(frame, return_exceptions=True)
        await handler._stop_tx(reason="proof cleanup")
    plain = _audio_on_socket(server, radio, key)
    await _start_tx(plain)
    await plain._handle_tx_audio(_pcm_tx_frame(b"bridge-after-force-off"))
    assert radio.pushed == [b"first", b"bridge-after-force-off"]
    await plain._stop_tx(reason="proof cleanup")


async def test_mor7091_hold_then_latched_transmit_keeps_sound(station):
    """One microphone stream sounds across the hold and the latched transmit."""
    server, managed = station
    key, primary = _session_key(server)
    owner = primary.tx_owner
    radio = _SessionLanRadio()
    handler = _audio_on_socket(server, radio, key)
    await _start_tx_mic(handler)
    await _page_down(managed, server._controller, primary, owner)
    await handler._handle_tx_audio(_pcm_tx_frame(b"hold"))
    await _page_up(managed, owner)
    with server._controller.bind(primary):
        assert await managed.transmit_on() is ManagedTxOutcome.ACCEPTED
    await handler._handle_tx_audio(_pcm_tx_frame(b"latched"))
    assert radio.pushed == [b"hold", b"latched"]
    await handler._stop_tx(reason="disconnect")
    await managed.force_off()


async def test_audio_cleanup_timeout_retains_owner_and_late_success_releases_it(
    station,
):
    server, managed = station
    key, primary = await remote(server)
    ticket = server._controller.attach(key, "auxiliary", "audio")
    gate = asyncio.Event()

    async def slow_stop(stop):
        await gate.wait()
        await stop

    handler = audio_handler(
        server,
        _SessionLanRadio(),
        ticket,
        track=lambda stop: server._controller_track_audio_stop(slow_stop(stop)),
    )
    await _start_tx(handler)
    with server._controller.bind(primary):
        await managed.ptt_down("native")
    with pytest.raises(TimeoutError):
        await handler._stop_tx(reason="lost", timeout=0.001)
    assert server._controller_audio_cleanup
    assert all(not task.cancelled() for task in server._controller_audio_cleanup)
    with pytest.raises(ControllerError, match="controller_audio_busy"):
        server._controller.claim_audio(ticket, object())
    with server._controller.bind(primary):
        with pytest.raises(ControllerError, match="controller_not_ready"):
            await managed.ptt_down("native")
    gate.set()
    await asyncio.gather(*server._controller_audio_cleanup)
    await asyncio.sleep(0)
    assert not server._controller_audio_cleanup
    server._controller.claim_audio(ticket, object())
    with server._controller.bind(primary):
        assert await managed.ptt_down("native") is ManagedTxOutcome.ACCEPTED


@pytest.mark.parametrize("result", [False, 0, 1, "error"])
async def test_refused_or_failed_close_never_claims_ready_rx(station, result):
    server, _ = station
    key, _ = await remote(server)

    async def close():
        if result == "error":
            raise OSError("test close refusal")
        return result

    stop = server._controller_track_audio_stop(close())
    await asyncio.gather(stop, return_exceptions=True)
    await asyncio.sleep(0)
    await server._controller.settle()
    assert server._controller.status()["state"] == "blocked"
    assert server._controller_audio_cleanup
    assert (
        await request(server, "POST", "/api/v1/controller", {"kind": "browser"})
    ).status == 503
    with pytest.raises(ControllerError):
        server._controller.credential(key)


async def test_provider_and_primary_loss_fence_before_cleanup_and_no_old_replay(
    station,
    monkeypatch,
):
    server, managed = station
    local = server._controller.capture()
    server._on_provider_generation(8)
    with pytest.raises(ControllerError):
        server._controller.validate(local)
    key, primary = await remote(server)
    release = AsyncMock(wraps=managed.release_ours)
    monkeypatch.setattr(managed, "release_ours", release)
    server._controller.disconnect_control("native")
    with pytest.raises(ControllerError):
        server._controller.validate(primary)
    await server._controller.settle()
    release.assert_awaited_once_with()
    fresh, current = await remote(server)
    source = object()
    audio = server._controller.attach(fresh, "auxiliary", "fresh-audio")
    server._controller.claim_audio(audio, source)
    assert not server._controller.release_audio(primary, source)
    server._controller.detach(primary)
    server._controller.validate(current)
    server._on_provider_generation(9)
    with pytest.raises(ControllerError):
        server._controller.credential(key)
    with pytest.raises(ControllerError):
        server._controller.validate(current)


async def test_revocation_during_session_convergence_drops_the_inflight_frame(
    station, monkeypatch
):
    server, managed = station
    key, primary = await remote(server)
    ticket = server._controller.attach(key, "auxiliary", "audio")
    radio = _SessionLanRadio()
    handler = audio_handler(server, radio, ticket)
    await _start_tx(handler)
    with server._controller.bind(primary):
        await managed.ptt_down("native")
    entered, release = asyncio.Event(), asyncio.Event()
    converge = radio.audio_session._converge_for_push

    async def delayed_converge():
        entered.set()
        await release.wait()
        await converge()

    monkeypatch.setattr(radio.audio_session, "_converge_for_push", delayed_converge)
    frame = asyncio.create_task(
        handler._handle_tx_audio(_pcm_tx_frame(b"old-generation"))
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        server._controller.revoke()
        release.set()
        await frame
        assert radio.pushed == []
    finally:
        release.set()
        await asyncio.gather(frame, return_exceptions=True)
        await handler._stop_tx(reason="proof cleanup")


@pytest.mark.parametrize("change", ["owner", "off", "lease", "not_true", "guard_error"])
async def test_inflight_frame_rechecks_owner_lease_and_guard_before_push(
    station, monkeypatch, change
):
    server, managed = station
    key, primary = await remote(server)
    ticket = server._controller.attach(key, "auxiliary", "audio")
    radio = _SessionLanRadio()
    handler = audio_handler(server, radio, ticket)
    await _start_tx(handler)
    with server._controller.bind(primary):
        await managed.ptt_down("native")
    entered, release = asyncio.Event(), asyncio.Event()
    converge = radio.audio_session._converge_for_push
    gate = handler._tx_gate
    fault = None

    async def current():
        if fault == "guard_error":
            raise OSError("test guard failure")
        if fault == "not_true":
            return 1
        return await gate()

    async def delayed_converge():
        entered.set()
        await release.wait()
        await converge()

    handler._tx_gate = current
    monkeypatch.setattr(radio.audio_session, "_converge_for_push", delayed_converge)
    frame = asyncio.create_task(handler._handle_tx_audio(_pcm_tx_frame(b"old-intent")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if change in ("owner", "off"):
            await managed.ptt_up("native")
            if change == "owner":
                auxiliary = server._controller.attach(key, "auxiliary", "frontend")
                server._controller.register_control(auxiliary)
                with server._controller.bind(auxiliary):
                    await managed.ptt_down("frontend")
        elif change == "lease":
            await handler._tx_lease.release()
        else:
            fault = change
        release.set()
        await frame
        assert radio.pushed == []
        fault = None
        if change == "owner":
            await managed.ptt_up("frontend")
        if change in ("owner", "off"):
            with server._controller.bind(primary):
                await managed.ptt_down("native")
        if change == "lease":
            await _start_tx(handler)
        await handler._handle_tx_audio(_pcm_tx_frame(b"fresh-deliberate-frame"))
        assert radio.pushed == [b"fresh-deliberate-frame"]
    finally:
        release.set()
        await asyncio.gather(frame, return_exceptions=True)
        await handler._stop_tx(reason="proof cleanup")


async def test_same_owner_ptt_off_on_drops_old_pcm_without_replacing_audio_lease(
    station, monkeypatch
):
    server, managed = station
    key, primary = await remote(server)
    ticket = server._controller.attach(key, "auxiliary", "audio")
    radio = _SessionLanRadio()
    handler = audio_handler(server, radio, ticket)
    entered, release = asyncio.Event(), asyncio.Event()
    converge = radio.audio_session._converge_for_push
    frame = None

    async def delayed_converge():
        entered.set()
        await asyncio.wait_for(release.wait(), 2)
        await converge()

    monkeypatch.setattr(radio.audio_session, "_converge_for_push", delayed_converge)
    try:
        await asyncio.wait_for(_start_tx(handler), 2)
        lease = handler._tx_lease
        assert lease is not None and not lease.released
        with server._controller.bind(primary):
            assert (
                await asyncio.wait_for(managed.ptt_down("native"), 2)
                is ManagedTxOutcome.ACCEPTED
            )
        before = await asyncio.wait_for(managed.snapshot(), 2)
        assert before.state.intent.kind is ManagedTxIntentKind.PTT
        assert before.state.intent.owner_token == "native"
        frame = asyncio.create_task(
            handler._handle_tx_audio(_pcm_tx_frame(b"old-ptt-interval"))
        )
        await asyncio.wait_for(entered.wait(), 2)
        assert not frame.done()
        assert radio.pushed == []

        assert (
            await asyncio.wait_for(managed.ptt_up("native"), 2)
            is ManagedTxOutcome.ACCEPTED
        )
        off = await asyncio.wait_for(managed.snapshot(), 2)
        assert off.state.intent.kind is ManagedTxIntentKind.RX
        with server._controller.bind(primary):
            assert (
                await asyncio.wait_for(managed.ptt_down("native"), 2)
                is ManagedTxOutcome.ACCEPTED
            )
        after = await asyncio.wait_for(managed.snapshot(), 2)
        assert after.state.intent == before.state.intent
        assert after.state.effect_epoch > before.state.effect_epoch
        assert server._controller.credential(key).generation == primary.generation
        server._controller.validate(primary)
        server._controller.validate(ticket)
        assert ticket.generation == primary.generation
        assert handler._tx_lease is lease and not lease.released
        assert not release.is_set() and not frame.done()

        release.set()
        await asyncio.wait_for(frame, 2)
        assert b"old-ptt-interval" not in radio.pushed
        await asyncio.wait_for(
            handler._handle_tx_audio(_pcm_tx_frame(b"fresh-ptt-interval")), 2
        )
        assert radio.pushed == [b"fresh-ptt-interval"]
    finally:
        release.set()
        try:
            if frame is not None:
                await asyncio.wait_for(asyncio.gather(frame, return_exceptions=True), 2)
        finally:
            await asyncio.wait_for(handler._stop_tx(reason="proof cleanup"), 2)
