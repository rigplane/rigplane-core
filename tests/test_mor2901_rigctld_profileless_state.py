"""Profile-less external rigctld serving: state, capabilities, WS (MOR-2901).

The rigctld client backend reports the model «External rigctld», which no
RigPlane profile names. Decision (b) of 2026-09-28: the server serves that
backend from what the backend itself reports, with no fabricated profile.

Pins:

- ``GET /api/v1/state`` and ``GET /api/v1/capabilities`` answer 200 for a
  rigctld radio with no model, with no profile-derived keys;
- the control WebSocket state envelope is delivered (registration baseline
  plus a broadcast delta) instead of closing silently;
- the provider-owned marker scopes the profile-less path to backends that
  declare it (capability Protocol, not a model-name string check);
- MOR-2012 still holds: an unidentified radio on a backend without
  provider-owned state (the Icom serial/LAN shape) refuses aloud.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from fake_rigctld import (
    FakeRigctldBehavior,
    FakeRigctldServer,
    FakeRigctldState,
)
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.core import state_store as state_store_module
from rigplane.core._bounded_queue import BoundedQueue
from rigplane.core.radio_protocol import (
    PROVIDER_VFO_SCHEMES,
    provider_state_vfo_scheme,
)
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.profiles import resolve_radio_profile
from rigplane.profiles.rig_loader import VALID_VFO_SCHEMES
from rigplane.testing.timing import VirtualClock
from rigplane.web import runtime_helpers
from rigplane.web import server as web_server_module
from rigplane.web.api_contract import RESPONSE_FIELD_CONTRACTS
from rigplane.web.server import WebConfig, WebServer

_SOURCE = SourceMetadata(source="test", provider="mor2901", transport="fake")

#: MOR-5718: the two documents the frontend replays through its real client
#: chain and two of its operator skins, the LCD Cockpit and the default
#: desktop layout (``mor5718-provider-owned-readouts.component.test.ts``) --
#: the capabilities body and the ``full`` state envelope of a connected
#: external rigctld. This suite keeps the file equal to what the server
#: emits; a producer change fails here until the file is recaptured and the
#: diff reviewed.
_FRONTEND_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "frontend"
    / "src"
    / "lib"
    / "transport"
    / "__tests__"
    / "fixtures"
    / "external-rigctld-capabilities.json"
)

#: What the daemon answered when the fixture was captured: its VFO, then the
#: frequency, the mode and the passband width of one ``m`` read, and PTT.
_ANSWERED: tuple[tuple[FieldPath, object], ...] = (
    (FieldPath.active("main", "freq_mode", "freq_hz"), 145_000_000),
    (FieldPath.active("main", "freq_mode", "mode"), "FM"),
    (FieldPath.active("main", "freq_mode", "filter_width"), 2500),
    (FieldPath.global_("tx_state", "ptt"), False),
    (FieldPath.active_slot("main"), "A"),
)
_HAMLIB = SourceMetadata(
    source="hamlib_response", provider="external_rigctld", transport="rigctld"
)


class _MemoryWriter:
    """Minimal asyncio.StreamWriter stand-in that captures written bytes."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:  # pragma: no cover - trivial
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:  # pragma: no cover - trivial
        return None

    def is_closing(self) -> bool:
        return False

    def get_extra_info(self, *_args: Any, **_kwargs: Any) -> Any:
        return ("127.0.0.1", 0)


def _status_and_json(writer: _MemoryWriter) -> tuple[int, dict]:
    text = bytes(writer.buffer).decode("ascii", errors="replace")
    status = int(text.split(" ", 2)[1])
    body = text.split("\r\n\r\n", 1)[1]
    return status, json.loads(body or "{}")


def _profileless_rigctld_server() -> WebServer:
    """A server whose rigctld radio resolves to no RigPlane profile."""
    radio = RigctldClientRadio(host="127.0.0.1", port=0)
    return WebServer(radio, WebConfig(host="127.0.0.1", port=0))


def _observe_backend_frequency(
    server: WebServer, freq: int, *, timestamp_monotonic: float
) -> None:
    """Feed one observation the way the backend's poller would.

    The stamp is an explicit argument so tests drive it from the shared
    virtual clock instead of the wall clock (MOR-4075).
    """
    server.command_state_store.apply(
        Observation(
            path=FieldPath.active("0", "freq_mode", "freq_hz"),
            value=freq,
            source=_SOURCE,
            timestamp_monotonic=timestamp_monotonic,
            provider_generation=server.command_state_store.provider_generation,
        )
    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_api_state_serves_200_from_backend_observations_only(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/api/v1/state`` answers 200 for a profile-less rigctld radio and
    carries only what the backend itself reported (MOR-2901 decision (b)).

    Virtual time: the backend stamp, the server ``time.monotonic`` reads and
    the store freshness clock run on the shared virtual clock, with no sleeps.
    """
    monkeypatch.setattr(
        state_store_module.FreshnessClock, "now", lambda self: virtual_clock.now
    )
    virtual_clock.scope_to(monkeypatch, web_server_module)
    server = _profileless_rigctld_server()
    _observe_backend_frequency(
        server, 14_070_000, timestamp_monotonic=virtual_clock.now
    )
    writer = _MemoryWriter()
    await server._handle_http(  # noqa: SLF001
        writer, "GET", "/api/v1/state", {"host": "localhost:8470"}
    )
    status, payload = _status_and_json(writer)
    assert status == 200
    assert payload["stateContractVersion"] == 1
    # The public receiver key for freq is freqHz (_RECEIVER_KEY_MAP).
    assert payload["main"]["freqHz"] == 14_070_000
    # No fabricated second receiver: the backend declares no dual_rx.
    assert "sub" not in payload


@pytest.mark.asyncio
async def test_api_capabilities_serves_200_without_profile_derived_keys() -> None:
    """``/api/v1/capabilities`` answers 200 for a profile-less rigctld radio:
    backend capabilities are served and no profile content is fabricated
    (MOR-2901 decision (b)).

    MOR-5718 correction: "no profile" is not a smaller document. The client's
    contract requires the topology and the catalogs whatever the radio, and
    it rejects a body that lacks them -- which left an external rigctld with
    no radio surface at all. The provider states them itself: the VFO shape
    of the state it reports, and empty catalogs where it declares none."""
    server = _profileless_rigctld_server()
    writer = _MemoryWriter()
    await server._handle_http(  # noqa: SLF001
        writer, "GET", "/api/v1/capabilities", {"host": "localhost:8470"}
    )
    status, payload = _status_and_json(writer)
    assert status == 200
    assert payload["model"] == "External rigctld"
    assert "tx" in payload["capabilities"]
    assert payload["receivers"] == 1
    # Required by the client's contract, stated by the provider.
    assert payload["vfoScheme"] == "single"
    assert payload["freqRanges"] == []
    assert payload["modes"] == []
    assert payload["modeFamilies"] == {}
    assert payload["filters"] == []
    assert payload["txBands"] is None
    # MOR-6232: the provider states its own preamp choices -- level 0
    # (off) while its daemon named no values -- the same way MOR-6175
    # serves its mode list here. Provider-stated, not profile content.
    assert payload["preValues"] == [0]
    # MOR-3879: the attenuator choices follow the same rule.
    assert payload["attValues"] == [0]
    # The server's own declared contract, with its one documented exception:
    # ``cwText`` is absent when no profile is resolved (docs/api/web.md).
    required = set(RESPONSE_FIELD_CONTRACTS["/api/v1/capabilities"]["required"])
    assert required - {"cwText"} <= set(payload)
    # Profile content stays absent rather than fabricated.
    for key in (
        "vfoReadback",
        "agcModes",
        "keyboard",
        "cwText",
        "filterConfig",
        "controls",
    ):
        assert key not in payload, key


@pytest.mark.asyncio
async def test_api_capabilities_omit_power_on_command_without_profile() -> None:
    """``powerOnCommand`` is derived from the profile, so the profile-less
    rigctld path omits it: MOR-2841 added the key to the profile-present
    path only, and the MOR-2901 correction must not leak it into the
    backend-reported payload."""
    server = _profileless_rigctld_server()
    writer = _MemoryWriter()
    await server._handle_http(  # noqa: SLF001
        writer, "GET", "/api/v1/capabilities", {"host": "localhost:8470"}
    )
    status, payload = _status_and_json(writer)
    assert status == 200
    assert "powerOnCommand" not in payload


@pytest.mark.asyncio
async def test_documents_match_the_frontend_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-5718: the frontend fixture is what this server emits.

    The frontend replays ``external-rigctld-capabilities.json`` through its
    real client chain, so the file has to stay the server's own output for a
    connected external rigctld that answered its reads: the capabilities body
    and the ``full`` state envelope, in one provider epoch. Clock-derived
    fields are pinned the way ``scripts/gen_state_wire_goldens.py`` pins the
    profile goldens (same helpers, so both fixture families pin alike).
    """
    from tests.web.test_state_wire_goldens import _GENERATOR

    for name in _GENERATOR._JITTER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    clock = VirtualClock(start=_GENERATOR._PINNED_MONOTONIC)
    clock.scope_to(monkeypatch, web_server_module)
    monkeypatch.setattr(runtime_helpers, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        state_store_module.FreshnessClock, "now", lambda self: clock.now
    )

    async with FakeRigctldServer(
        # MOR-6175: a daemon that answers ``M ?`` lends its mode list to
        # this document, and tests/test_mor6175_rigctld_modes.py pins that
        # server output through the real server. The committed fixture is
        # the other real case -- a daemon that names no modes, the
        # MOR-5718 scenario the frontend replays with ``modes: []`` -- so
        # this daemon refuses the query.
        behavior=FakeRigctldBehavior(unsupported_commands={"M ?"}),
        # MOR-6177: the fixture predates the meter levels; pin this daemon's
        # masks without STRENGTH/SWR/RFPOWER_METER/RFPOWER so the committed
        # document stays the meter-less case. The meter-bearing document is
        # covered in tests/test_rigctld_client_backend.py.
        state=FakeRigctldState(
            dump_state_get_level="0xfffffffea7ffefff",
            dump_state_set_level="0xfffeff7083ffefff",
        ),
    ) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port)
        await radio.connect()
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
        store = server.command_state_store
        for path, value in _ANSWERED:
            store.apply(
                Observation(
                    path=path,
                    value=value,
                    source=_HAMLIB,
                    timestamp_monotonic=clock.now,
                    provider_generation=store.provider_generation,
                )
            )
        with _GENERATOR._pinned_liveness():
            envelope = await _GENERATOR._capture_http_state_envelope(server)
        writer = _MemoryWriter()
        await server._handle_http(  # noqa: SLF001
            writer, "GET", "/api/v1/capabilities", {"host": "localhost:8470"}
        )
        status, capabilities = _status_and_json(writer)
        assert status == 200
        # The generator's own pin for every capabilities golden: whether the
        # optional aiortc extra is installed is a fact of the machine.
        capabilities["webrtc"]["available"] = False
        await radio.disconnect()

    committed = json.loads(_FRONTEND_FIXTURE.read_text(encoding="utf-8"))
    assert capabilities == committed["capabilities"]
    assert envelope == committed["state"]
    # One provider epoch across both documents: the client accepts the state
    # only against capabilities of the same generation.
    assert envelope["providerGeneration"] == capabilities["providerGeneration"]
    # The reading the page has to show is in the envelope, observed.
    assert envelope["data"]["main"]["freqHz"] == 145_000_000
    assert envelope["data"]["main"]["mode"] == "FM"
    assert envelope["data"]["fieldStatus"]["main.mode"]["observed"] is True


#: MOR-5718: the same two documents for an external rigctld whose CONFIGURED
#: model resolves to a RigPlane profile -- one model with a single receiver
#: and absolute A/B slots (FT-991A: ``ab`` / ``absolute``), one with two
#: receivers and no A/B (IC-7610: ``main_sub`` / ``none``). Replayed by
#: ``mor5718-recognized-model-readouts.component.test.ts``.
_RECOGNIZED_MODELS = ("FT-991A", "IC-7610")
_RECOGNIZED_FIXTURE = _FRONTEND_FIXTURE.with_name(
    "external-rigctld-recognized-model.json"
)


async def _capture_recognized_model_documents(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> tuple[dict, dict]:
    """The server's two documents for one configured model, pinned like the
    profile-less capture.

    The readings take the real road: the fake daemon answers ``f`` / ``m``
    (``7074000`` / ``PKTUSB``) and the rest, the backend's own decoder turns
    the answers into observations, and the server's store binds them -- no
    hand-written ``Observation`` stands in for the backend.
    """
    from rigplane.backends.rigctld_client.observations import (
        RigctldClientObservationAdapter,
    )
    from tests.web.test_state_wire_goldens import _GENERATOR

    for name in _GENERATOR._JITTER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    clock = VirtualClock(start=_GENERATOR._PINNED_MONOTONIC)
    clock.scope_to(monkeypatch, web_server_module)
    monkeypatch.setattr(runtime_helpers, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        state_store_module.FreshnessClock, "now", lambda self: clock.now
    )

    async with FakeRigctldServer(
        # MOR-6177: the committed fixture predates the meter levels; pin
        # this daemon's masks without STRENGTH/SWR/RFPOWER_METER/RFPOWER so
        # the capture stays the meter-less topology case it replays.
        state=FakeRigctldState(
            frequency_hz=7_074_000,
            mode="PKTUSB",
            passband_hz=2400,
            dump_state_get_level="0xfffffffea7ffefff",
            dump_state_set_level="0xfffeff7083ffefff",
        )
    ) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, model=model)
        await radio.connect()
        try:
            server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
            store = server.command_state_store
            adapter = RigctldClientObservationAdapter(radio, clock=lambda: clock.now)
            answered = [
                *await adapter.read_freq_mode_controls(),
                await adapter.read_ptt(),
                *await adapter.read_slow_controls(),
            ]
            active_vfo = await adapter.read_active_vfo()
            assert active_vfo is not None, "the daemon answers its VFO"
            for observation in (*answered, active_vfo):
                store.apply_current(observation)
            with _GENERATOR._pinned_liveness():
                envelope = await _GENERATOR._capture_http_state_envelope(server)
            writer = _MemoryWriter()
            await server._handle_http(  # noqa: SLF001
                writer, "GET", "/api/v1/capabilities", {"host": "localhost:8470"}
            )
            status, capabilities = _status_and_json(writer)
            assert status == 200
            capabilities["webrtc"]["available"] = False
            return capabilities, envelope
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("model", _RECOGNIZED_MODELS)
async def test_recognized_model_lends_its_catalogs_never_the_state_shape(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-5718: a configured model that resolves to a profile changes the
    catalogs the server serves, never the SHAPE of the state.

    An external rigctld reads what the daemon answers -- one receiver-level
    readout -- whatever ``--model`` says. With a recognized model the profile
    resolved, and the documents advertised ITS topology (``ab`` /
    ``absolute``), so the client looked for per-slot A/B readings that no
    daemon supplies and blanked the frequency and the mode that were in the
    state. The provider owns the state, so its topology wins: ``single``,
    one receiver, no slot readback, in ``/api/v1/capabilities`` and in its
    ``/api/v1/info`` sibling alike.
    """
    capabilities, envelope = await _capture_recognized_model_documents(
        monkeypatch, model
    )
    # The profile resolved, so its catalogs are served...
    assert capabilities["model"] == model
    assert capabilities["modes"]
    assert capabilities["freqRanges"]
    # ...and never the shape of a state the provider read itself.
    assert capabilities["vfoScheme"] == "single"
    assert capabilities["receivers"] == 1
    assert "vfoReadback" not in capabilities
    assert envelope["data"]["main"]["freqHz"] == 7_074_000
    assert envelope["data"]["main"]["mode"] == "PKTUSB"
    assert envelope["data"]["fieldStatus"]["main.mode"]["observed"] is True
    assert envelope["providerGeneration"] == capabilities["providerGeneration"]

    # The frontend replays exactly these documents.
    committed = json.loads(_RECOGNIZED_FIXTURE.read_text(encoding="utf-8"))
    if committed.get(model) != {"capabilities": capabilities, "state": envelope}:
        # The recapture a producer change needs: recapture, review the diff,
        # commit the file.
        print(
            f"MOR5718-CAPTURE {model} "
            + json.dumps(
                {"capabilities": capabilities, "state": envelope}, sort_keys=True
            )
        )
        raise AssertionError(
            f"the committed documents for {model} differ from the server's output"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", _RECOGNIZED_MODELS)
async def test_recognized_model_keeps_the_ab_selection_its_daemon_supports(
    model: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-5718: the readout is one; the A/B SELECTION is the daemon's own.

    The single readout describes the STATE (the VFO the radio has selected),
    and it must not retire the selection the daemon still accepts: the
    ``vfo`` tag -- published exactly when the daemon answered its VFO, the
    same fact that admits ``set_vfo_slot`` -- stays in the document next to
    ``vfoScheme: single``, whatever model is configured. A daemon that
    refuses the VFO probe publishes no tag: the readout remains, with no A/B
    to select. The client gates its selector and its ``set_vfo`` on the tag.
    """
    capabilities, _envelope = await _capture_recognized_model_documents(
        monkeypatch, model
    )
    assert capabilities["vfoScheme"] == "single"
    assert "vfo" in capabilities["capabilities"]

    # The daemon refuses the VFO probe (the ``v`` query): nothing to select.
    async with FakeRigctldServer(
        behavior=FakeRigctldBehavior(unsupported_commands={"v"})
    ) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, model=model)
        await radio.connect()
        try:
            assert not radio.supports_command("set_vfo_slot")
            server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
            writer = _MemoryWriter()
            await server._handle_http(  # noqa: SLF001
                writer, "GET", "/api/v1/capabilities", {"host": "localhost:8470"}
            )
            status, without_vfo = _status_and_json(writer)
            assert status == 200
            assert without_vfo["vfoScheme"] == "single"
            assert "vfo" not in without_vfo["capabilities"]
            assert without_vfo["modes"] == capabilities["modes"]
        finally:
            await radio.disconnect()


@pytest.mark.asyncio
async def test_recognized_model_info_lends_its_catalogs_never_the_state_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``/api/v1/info`` sibling publishes the same provider topology."""
    radio = RigctldClientRadio(host="127.0.0.1", port=0, model="FT-991A")
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = _MemoryWriter()
    await server._handle_http(  # noqa: SLF001
        writer, "GET", "/api/v1/info", {"host": "localhost:8470"}
    )
    status, info = _status_and_json(writer)
    assert status == 200
    facts = info["capabilities"]
    assert facts["modes"]
    assert facts["vfoScheme"] == "single"
    assert facts["maxReceivers"] == 1
    assert "vfoReadback" not in facts


def test_provider_state_vfo_scheme_is_the_one_typed_lookup() -> None:
    """MOR-5718: every radio class answers the lookup, and only a value of
    the contract is a statement.

    An unconstrained test double passes every ``hasattr`` probe the 3.11
    ``isinstance`` check of ``ProviderOwnedStateCapable`` makes, so the marker
    alone handed the web layer a ``Mock`` for ``vfoScheme`` and both documents
    answered 500. The lookup answers ``None`` for that double, for a radio
    without the member, and for a member holding anything but the four
    contract values."""
    assert PROVIDER_VFO_SCHEMES == VALID_VFO_SCHEMES
    rigctld = RigctldClientRadio(host="127.0.0.1", port=0)
    assert provider_state_vfo_scheme(rigctld) == "single"
    assert provider_state_vfo_scheme(MagicMock()) is None
    assert provider_state_vfo_scheme(SimpleNamespace(model="Mystery Rig")) is None
    assert (
        provider_state_vfo_scheme(SimpleNamespace(provider_vfo_scheme=MagicMock()))
        is None
    )
    assert provider_state_vfo_scheme(SimpleNamespace(provider_vfo_scheme="ab")) == "ab"


def _double_passing_the_provider_owned_probe() -> MagicMock:
    """A radio that passes the provider-owned probe on every interpreter.

    The member is set explicitly: ``tests/test_web_server.py`` drives the
    server with a bare ``MagicMock``, which satisfies the ``hasattr`` probe of
    Python 3.11 without it. This double states no contract scheme either way.
    """
    radio = MagicMock(spec=RigctldClientRadio)
    radio.capabilities = set()
    radio.provider_vfo_scheme = MagicMock()
    return radio


@pytest.mark.asyncio
async def test_double_stating_no_scheme_keeps_the_profile_topology() -> None:
    """MOR-5718 regression: the provider topology overrides nothing a radio
    did not state.

    The double passes ``isinstance(radio, ProviderOwnedStateCapable)`` and its
    ``provider_vfo_scheme`` is a ``Mock``. Served verbatim, that ``Mock``
    reached ``json.dumps`` and turned ``/api/v1/info`` and
    ``/api/v1/capabilities`` into a 500 for a radio with a resolved profile.
    The profile's own shape is served instead.
    """
    profile = resolve_radio_profile(model="FT-991A")
    radio = _double_passing_the_provider_owned_probe()
    radio.profile = profile
    radio.model = "FT-991A"
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    for route in ("/api/v1/info", "/api/v1/capabilities"):
        writer = _MemoryWriter()
        await server._handle_http(  # noqa: SLF001
            writer, "GET", route, {"host": "localhost:8470"}
        )
        status, document = _status_and_json(writer)
        assert status == 200, route
        facts = document["capabilities"] if route.endswith("/info") else document
        assert facts["vfoScheme"] == profile.vfo_scheme


@pytest.mark.asyncio
async def test_profile_less_double_stating_no_scheme_fabricates_no_shape() -> None:
    """With no profile and no stated scheme the document invents neither: it
    answers 200 with no ``vfoScheme``, as it did before MOR-5718."""
    radio = _double_passing_the_provider_owned_probe()
    radio.model = "Mystery Rig"
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = _MemoryWriter()
    await server._handle_http(  # noqa: SLF001
        writer, "GET", "/api/v1/capabilities", {"host": "localhost:8470"}
    )
    status, payload = _status_and_json(writer)
    assert status == 200
    assert "vfoScheme" not in payload


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_control_ws_state_envelope_flows_without_closing(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control WebSocket state path survives a profile-less rigctld
    radio: the registration baseline and a broadcast delta are both
    delivered — on main the same calls raise and the socket closes
    silently (MOR-2901).

    Virtual time: the backend stamp, the server ``time.monotonic`` reads and
    the store freshness clock run on the shared virtual clock, with no sleeps.
    """
    monkeypatch.setattr(
        state_store_module.FreshnessClock, "now", lambda self: virtual_clock.now
    )
    virtual_clock.scope_to(monkeypatch, web_server_module)
    server = _profileless_rigctld_server()
    queue: BoundedQueue[dict[str, Any]] = BoundedQueue(maxsize=8)
    baseline = server.register_control_event_queue(queue)  # noqa: SLF001
    assert baseline["type"] == "full"
    _observe_backend_frequency(
        server, 14_070_000, timestamp_monotonic=virtual_clock.now
    )
    server._last_state_broadcast = 0.0  # noqa: SLF001
    server._broadcast_state_update(force=True)  # noqa: SLF001
    event = queue.get_nowait()
    assert event["type"] == "state_update"
    assert event["data"]["type"] == "delta"


def test_provider_owned_marker_scopes_the_profile_less_path() -> None:
    """The profile-less path is scoped by a capability Protocol marker, not
    a model-name check: the rigctld client declares it, an arbitrary radio
    object does not (MOR-2901)."""
    from rigplane.core.radio_protocol import ProviderOwnedStateCapable

    assert isinstance(
        RigctldClientRadio(host="127.0.0.1", port=0), ProviderOwnedStateCapable
    )
    assert not isinstance(
        SimpleNamespace(model="Mystery Rig"), ProviderOwnedStateCapable
    )


@pytest.mark.asyncio
async def test_mor2012_unidentified_profile_driven_radio_still_refuses() -> None:
    """MOR-2012 pin: a radio whose model matches no profile and whose
    backend declares no provider-owned state (the Icom serial/LAN shape)
    keeps the loud refusal — the profile-less path must not reach it, so
    the public state build still raises and the route answers 500."""
    radio = SimpleNamespace(
        model="Mystery Rig", backend_id="icom_serial", capabilities=set()
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    with pytest.raises(ValueError):
        server._build_public_state_from_snapshot(  # noqa: SLF001
            server.command_state_store.snapshot()
        )
    writer = _MemoryWriter()
    await server._handle_http(  # noqa: SLF001
        writer, "GET", "/api/v1/state", {"host": "localhost:8470"}
    )
    status, payload = _status_and_json(writer)
    assert status == 500
    assert payload == {"error": "internal server error"}
