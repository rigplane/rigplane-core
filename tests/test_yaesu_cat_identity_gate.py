"""MOR-3064: connect-time identity gate for the Yaesu CAT backend.

Pins the ``ID;`` gate in :class:`rigplane.backends.yaesu_cat.radio.YaesuCatRadio`:
every connect probes the radio's model ID before any IF seeding, ``connected``
never latches on a bare transport-open, silence/malformed answers hold the
open port under a bounded re-read, a wrong radio records
``identity_mismatch``, and only POWER ON passes while the hold owns the port.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from unittest.mock import AsyncMock, create_autospec

import aiohttp
import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import (
    CatCommandRejected,
    CatQueryResponse,
    CatTimeoutError,
    CatTransportError,
    YaesuCatTransport,
)
from rigplane.core.radio_protocol import (
    RadioIdentity,
    RadioIdentityStatus,
    ReplyObservable,
    serial_identity_hold,
)
from rigplane.core.serial_health import (
    SerialLinkHealth,
    serial_poll_timeouts_count,
    serial_poll_timeout_evidence,
)
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.rig_loader import load_rig
from rigplane.runtime.managed_tx_composition import ManagedTxCompositionPort
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web.runtime_helpers import connection_reply_stamp
from rigplane.web.server import WebConfig, WebServer

_RIGS_DIR = Path(__file__).parents[1] / "rigs"
# Bench-measured FTX-1 IF; frame (see tests/test_ftx1_radio.py,
# TestGetIfStatus.MEASURED_FRAME) — used verbatim so the seed assertions
# ride on a frame the parser is already known to accept.
_IF_FRAME = "IF00000014228000+000000200003"
# The serial node ``make_radio`` opens its radio and the fake on.
_FAKE_CAT_DEVICE = "/dev/fake-cat"


class FakeCatTransport:
    """Scripted stand-in for ``YaesuCatTransport`` (no serial I/O).

    Built from the producer's type (owner rule): every public data attribute
    of the real transport is here, and
    ``test_fake_cat_transport_exposes_the_real_transport_data_surface`` fails
    when one goes missing. MOR-5122: ``last_reply_monotonic`` was missing
    while ``YaesuCatRadio.last_reply_monotonic`` forwards into the transport,
    so ``/api/v1/state`` and ``/api/v1/info`` answered 500.

    ``answers`` are consumed one per ``query`` in order; an exhausted list
    answers with ``CatTimeoutError`` (a silent radio). An ``Exception`` entry
    is raised instead of returned. ``on_probe`` runs before each ``ID;``
    answer resolves, so a test can mutate the radio mid-probe. ``device`` is
    the serial node the transport stands for: the node its radio opens, as
    the real ``YaesuCatTransport(device=...)`` takes it.

    Reply evidence is the real transport's own, not a parallel counter: the
    same ``SerialLinkHealth``, fed the way ``YaesuCatTransport.query`` feeds
    it. A returned answer or a ``CatCommandRejected`` entry (the radio
    answered ``?;``) is a protocol reply and stamps ``last_reply_monotonic``;
    a timeout is not. ``TIMEOUT_THRESHOLD`` qualifying timeouts in a row make
    ``no_reply``: the stream stays open (``io_available``) for recovery reads
    while ``connected`` turns ``False``, so the radio is not ready. An answer
    comes back as the real ``CatQueryResponse``: only the radio's acceptance
    of the decoded reply (``record_response()``) clears silence, and a reply
    the decoder rejects leaves the link silent, as on the real transport.
    """

    def __init__(
        self,
        answers: Sequence[str | Exception] = (),
        *,
        open_port: bool = True,
        device: str = _FAKE_CAT_DEVICE,
    ) -> None:
        self._port_open = False
        self._device = device
        self._writer: object | None = None
        self._link_health = SerialLinkHealth()
        self.stats = SimpleNamespace(reconnects=0)
        self._last_valid_frame_monotonic: float | None = None
        # The fake opens no serial port, so an OS open error never happens;
        # like the real transport's, the radio clears it after reporting it.
        self.serial_open_os_error: SerialOpenOsError | None = None
        self.open_port = open_port
        self.connect_calls = 0
        self.close_calls = 0
        self.queries: list[str] = []
        self.writes: list[str] = []
        self.answers: list[str | Exception] = list(answers)
        self.probe_gate: asyncio.Event | None = None
        self.on_probe: Callable[[], None] | None = None
        self.baudrate = 38400
        self.timeout = 1.0

    @property
    def io_available(self) -> bool:
        return self._port_open

    @property
    def device(self) -> str:
        """The serial node this transport opens; read-only, as the real one's.

        MOR-5664 made the real transport's ``device`` public: a reconnect can
        move a re-enumerated adapter onto another node, so a reader that
        records the path takes it from the transport in use.
        """
        return self._device

    @property
    def connected(self) -> bool:
        """The real transport's rule: an open stream whose link still responds."""
        return self.io_available and self._link_health.responding

    @property
    def no_reply(self) -> bool:
        return self._link_health.no_reply

    @property
    def last_valid_frame_monotonic(self) -> float | None:
        return self._last_valid_frame_monotonic

    @last_valid_frame_monotonic.setter
    def last_valid_frame_monotonic(self, stamp: float | None) -> None:
        # The real setter: clearing the frame stamp clears the protocol
        # reply's too, so ``disconnect`` clears both before the port closes.
        self._last_valid_frame_monotonic = stamp
        if stamp is None:
            self._link_health.last_reply_monotonic = None

    @property
    def last_reply_monotonic(self) -> float | None:
        """Latest reply time, or ``None`` until one arrives in this open."""
        return self._link_health.last_reply_monotonic

    def bind_provider_generation(self, _capture: Callable[[], int]) -> None:
        """Accept the poller's binding; scripted exchanges resolve inline."""

    def set_baudrate(self, baudrate: int) -> bool:
        """``YaesuCatTransport.set_baudrate`` on a port with no pyserial object.

        Closed, the rate is remembered for the open; open, it cannot be
        retuned — so the connect-time baud search (MOR-4207) asks nothing
        more and these pins keep their one ``ID;`` per connect.
        """
        if self.io_available:
            return False
        self.baudrate = baudrate
        return True

    async def connect(self) -> None:
        if self._port_open:
            return  # as the real transport: an open stream is kept, not reopened
        self.connect_calls += 1
        self.last_valid_frame_monotonic = None
        if self.open_port:
            self._port_open = True
            self._writer = object()
            self._link_health.record_open()

    async def close(self) -> None:
        self.close_calls += 1
        self.last_valid_frame_monotonic = None
        self._port_open = False
        self._writer = None

    async def query(self, command: str, **_: object) -> str:
        self.queries.append(command)
        if not self.io_available:
            raise CatTransportError("Transport not connected")
        # Taken before the exchange, as the real ``query`` takes them before
        # its write: a reply that outlives this open stream credits nothing.
        health = self._link_health
        health_generation = health.generation
        writer = self._writer

        def response_is_current() -> bool:
            # The real transport's currency, reduced to what the fake models:
            # the same open stream (``connect`` gives it a new writer).
            return self.io_available and self._writer is writer

        def record_response() -> None:
            if response_is_current() and health.generation == health_generation:
                health.record_response()

        if command == "ID;":
            if self.on_probe is not None:
                self.on_probe()
            if self.probe_gate is not None:
                await self.probe_gate.wait()
        if not self.answers:
            if serial_poll_timeouts_count.get() and response_is_current():
                health.observe_poll(
                    now=time.monotonic(),
                    pending=False,
                    timeout_delta=1,
                    answer_window=self.timeout,
                    watchdog_interval=0.0,
                )
            raise CatTimeoutError(
                f"Read timeout waiting for {command!r}", command=command
            )
        answer = self.answers.pop(0)
        if isinstance(answer, CatCommandRejected):
            if response_is_current():
                health.record_reply(time.monotonic())
            raise answer
        if isinstance(answer, Exception):
            raise answer
        if response_is_current():
            health.record_reply(time.monotonic())
        return CatQueryResponse(answer, response_is_current, record_response)

    async def write(self, command: str, **_: object) -> None:
        self.writes.append(command)
        # The real ``write`` checks the open stream, not the link's health:
        # a safety release goes out on a silent link too.
        if not self.io_available:
            raise CatTransportError("Transport not connected")


def make_radio(
    *,
    expected_ids: tuple[str, ...] = (),
    answers: Sequence[str | Exception] = (),
    open_port: bool = True,
) -> tuple[YaesuCatRadio, FakeCatTransport]:
    """Build a real ``YaesuCatRadio`` over a scripted fake transport.

    ``expected_ids`` always overrides the profile's ``[identity]`` block so
    the pins keep their meaning when real profiles gain expected IDs.
    """
    config = replace(
        load_rig(_RIGS_DIR / "ftx1.toml"), expected_identity_ids=expected_ids
    )
    driver = SimpleNamespace(stop_rx=AsyncMock(), stop_tx=AsyncMock())
    radio = YaesuCatRadio(_FAKE_CAT_DEVICE, profile=config, audio_driver=driver)
    transport = FakeCatTransport(answers, open_port=open_port, device=_FAKE_CAT_DEVICE)
    radio._transport = transport
    return radio, transport


def _fast_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(YaesuCatRadio, "_IDENTITY_REREAD_BACKOFF_S", (0.01,))
    monkeypatch.setattr(YaesuCatRadio, "_IDENTITY_REREAD_STEADY_S", 0.01)


@pytest.mark.parametrize("composition_state", ["owed", "not_owed", "absent"])
async def test_identity_answer_arms_before_if_seed(composition_state: str) -> None:
    radio, transport = make_radio(expected_ids=("0840",))
    await transport.connect()
    order: list[str] = []
    composition = create_autospec(ManagedTxCompositionPort, instance=True)
    composition.release_required = composition_state == "owed"

    async def arm(writer: object) -> None:
        assert writer is transport._writer
        order.append("arm")

    async def seed() -> None:
        order.append("seed")

    composition.transport_ready.side_effect = arm
    radio._managed_tx_composition = (
        None if composition_state == "absent" else composition
    )
    radio._seed_state_from_if = AsyncMock(side_effect=seed)
    try:
        assert await radio._resolve_identity_answer("0840") is True
        assert order == (["seed"] if composition_state == "absent" else ["arm", "seed"])
    finally:
        await transport.close()


# ---------------------------------------------------------------------------
# The fake itself
# ---------------------------------------------------------------------------


def _public_data_attributes(obj: object) -> set[str]:
    """Public properties and public instance variables of ``obj``; methods aside."""
    return {
        name
        for name, member in inspect.getmembers(type(obj))
        if not name.startswith("_") and not callable(member)
    } | {name for name in vars(obj) if not name.startswith("_")}


def test_fake_cat_transport_exposes_the_real_transport_data_surface() -> None:
    """A fake is built from the producer's type (owner rule): every public
    data attribute of a real ``YaesuCatTransport`` exists on the fake.

    MOR-5122: ``last_reply_monotonic`` did not. Python 3.11 answers
    ``isinstance(radio, ReplyObservable)`` with ``hasattr``, which ran the
    radio's property into that gap and took the ``None`` branch, so the gap
    passed; Python 3.12 (``inspect.getattr_static``) answered True and
    ``/api/v1/state`` and ``/api/v1/info`` returned 500. This check reads the
    same ``hasattr``, so a property that raises counts as missing.
    """
    expected = _public_data_attributes(YaesuCatTransport(device="/dev/unused"))
    # The derivation must find the real surface; an empty set would pass for free.
    assert {
        "connected",
        "device",
        "last_reply_monotonic",
        "serial_open_os_error",
    } <= expected
    fake = FakeCatTransport()
    missing = sorted(name for name in expected if not hasattr(fake, name))
    assert missing == [], f"FakeCatTransport lacks real-transport attributes: {missing}"


def test_fake_cat_transport_device_is_the_node_in_use() -> None:
    """``device`` names the serial node in use, read-only — as the real one's.

    MOR-5664: a reconnect can re-resolve the real transport onto another
    node, so ``YaesuCatTransport.device`` is where the path in use is read.
    """
    fake = FakeCatTransport(device="/dev/unused")
    assert fake.device == YaesuCatTransport(device="/dev/unused").device
    with pytest.raises(AttributeError):
        fake.device = "/dev/other"  # type: ignore[misc]
    # Installed over a radio, the fake names that radio's node.
    radio, transport = make_radio()
    assert transport.device == radio._device == _FAKE_CAT_DEVICE


async def test_fake_cat_transport_reply_evidence_follows_the_real_transport() -> None:
    # A rejection is the radio answering ``?;``: a reply, as in the real
    # transport. It is the FIRST exchange on a fresh connection, so the stamp
    # can only be the rejection's own — no earlier answer supplies it.
    rejected = FakeCatTransport([CatCommandRejected("ID;")])
    await rejected.connect()
    with pytest.raises(CatCommandRejected):
        await rejected.query("ID;")
    assert isinstance(rejected.last_reply_monotonic, float)

    transport = FakeCatTransport(["ID0840"])
    await transport.connect()
    # An open port and a write are not a reply.
    assert transport.serial_open_os_error is None
    await transport.write("FA;")
    assert transport.last_reply_monotonic is None

    assert await transport.query("ID;") == "ID0840"
    assert isinstance(transport.last_reply_monotonic, float)
    # Read-only, as the real transport's property is.
    with pytest.raises(AttributeError):
        transport.last_reply_monotonic = 1.0

    # A new open clears the stamp, as the real ``connect`` and ``close`` do.
    await transport.close()
    assert transport.last_reply_monotonic is None
    await transport.connect()
    assert transport.last_reply_monotonic is None


async def test_fake_cat_transport_silence_counts_to_no_reply() -> None:
    silent = FakeCatTransport()
    await silent.connect()
    for _ in range(SerialLinkHealth.TIMEOUT_THRESHOLD - 1):
        with pytest.raises(CatTimeoutError):
            await silent.query("FA;")
        assert silent.no_reply is False
        assert silent.connected is True
    assert silent.last_reply_monotonic is None

    with pytest.raises(CatTimeoutError):
        await silent.query("FA;")
    # The real transport's contract: the stream stays open, the link is silent.
    assert silent.no_reply is True
    assert silent.io_available is True
    assert silent.connected is False

    # A returned answer is a protocol reply, but not recovery by itself:
    # only the real ``record_response()`` — which the radio runs once it has
    # decoded the reply — clears silence.
    silent.answers.append("FA14228000;")
    reply = await silent.query("FA;")
    assert isinstance(reply, CatQueryResponse)
    assert silent.last_reply_monotonic is not None
    assert silent.no_reply is True
    assert silent.connected is False
    reply.record_response()
    assert silent.no_reply is False
    assert silent.connected is True

    # A poll that contains its own timeouts does not report link silence
    # (MOR-2861): only qualifying timeouts count.
    with serial_poll_timeout_evidence(counts_for_link=False):
        for _ in range(SerialLinkHealth.TIMEOUT_THRESHOLD + 1):
            with pytest.raises(CatTimeoutError):
                await silent.query("RM1;")
    assert silent.no_reply is False
    assert silent.connected is True


async def test_radio_over_the_fake_is_a_reply_observable_on_every_python() -> None:
    """The MOR-5122 read: ``connection_reply_stamp`` runs the radio's
    ``last_reply_monotonic`` property. Over the unfixed fake it raised on
    Python 3.12 and answered ``None`` on 3.11 (the ``hasattr`` branch).

    The one exchange is a protocol reply the decoder rejects (``ID08;``
    fails the profile's ``ID{model:04d};``), so no decoded frame exists:
    the stamp the helper returns can only come from its ``ReplyObservable``
    read.
    """
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID08"])
    assert connection_reply_stamp(radio) is None
    await radio.connect()
    assert isinstance(radio, ReplyObservable)
    protocol_stamp = transport.last_reply_monotonic
    assert protocol_stamp is not None  # the radio answered ...
    assert radio.last_valid_frame_monotonic is None  # ... a frame the decoder rejects
    assert connection_reply_stamp(radio) == protocol_stamp
    await radio.disconnect()
    assert connection_reply_stamp(radio) is None


async def test_counted_timeouts_leave_io_open_and_make_the_radio_unready() -> None:
    """The real transport's serial health contract (MOR-4841) over the fake.

    ``TIMEOUT_THRESHOLD`` qualifying timeouts on a verified link leave the
    stream open for recovery reads while the radio reports neither connected
    nor ready; a reply the decoder rejects changes nothing; only a decoded
    reply restores readiness.
    """
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID0840", _IF_FRAME])
    await radio.connect()
    assert radio.control_connected and radio.radio_ready

    threshold = SerialLinkHealth.TIMEOUT_THRESHOLD
    for miss in range(1, threshold + 1):
        with pytest.raises(CatTimeoutError):
            await radio.get_freq()
        silent = miss >= threshold
        assert transport.io_available is True  # the port stays open
        assert transport.no_reply is silent
        assert radio.control_connected is not silent
        assert radio.connected is not silent
        assert radio.radio_ready is not silent

    # ``FA08;`` matches the request, so the transport returns it as a reply;
    # the profile's ``FA{freq:09d};`` rejects it. A reply, not recovery.
    transport.answers.append("FA08")
    with pytest.raises(ValueError):
        await radio.get_freq()
    assert transport.last_reply_monotonic is not None
    assert transport.no_reply is True
    assert radio.radio_ready is False

    # A decoded reply runs the real ``record_response()``.
    transport.answers.append("FA014074000")
    assert await radio.get_freq() == 14_074_000
    assert transport.no_reply is False
    assert radio.control_connected and radio.connected and radio.radio_ready
    await radio.disconnect()


# ---------------------------------------------------------------------------
# Identity statuses
# ---------------------------------------------------------------------------


async def test_identity_is_none_before_any_connect() -> None:
    radio, _transport = make_radio()
    assert radio.connection_identity is None


async def test_verified_answer_completes_the_connect_and_probes_before_if() -> None:
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID0840", _IF_FRAME])
    await radio.connect()

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.VERIFIED
    assert identity.expected_model == "FTX-1"
    assert identity.answered_id == "0840"
    assert identity.answered_model == "FTX-1"
    assert radio.connected is True
    assert radio.radio_ready is True
    # The ID probe runs BEFORE the IF seed (MOR-3064 gate order).
    assert transport.queries[:2] == ["ID;", "IF;"]


async def test_answer_without_expected_metadata_stays_unverified() -> None:
    radio, transport = make_radio(answers=["ID0840", _IF_FRAME])
    await radio.connect()

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.UNVERIFIED
    assert identity.answered_id == "0840"
    assert identity.answered_model is None
    assert radio.connected is True
    assert transport.queries[:2] == ["ID;", "IF;"]


@pytest.mark.parametrize(
    ("answers", "identity_status", "ready"),
    [
        (["ID0840", _IF_FRAME], "verified", True),
        (["ID1234"], "identity_mismatch", False),
    ],
)
async def test_http_state_control_connection_tracks_transport(
    answers: list[str], identity_status: str, ready: bool
) -> None:
    radio, transport = make_radio(expected_ids=("0840",), answers=answers)
    async with radio:
        server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        # The real HTTP dispatcher without the CAT poller (as
        # test_web_usb_pairing_integration binds it): the poller's reads would
        # exhaust the script, and three qualifying timeouts silence the link —
        # ``test_counted_timeouts_leave_io_open_and_make_the_radio_unready`` —
        # before this pin reads the state of a connected transport.
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        try:
            url = f"http://127.0.0.1:{server.port}/api/v1/state"
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5.0)
            ) as session:
                async with session.get(url) as response:
                    assert response.status == 200
                    live = (await response.json())["connection"]
                assert live["controlConnected"] is True
                assert live["radioReady"] is ready
                assert live["identity"]["status"] == identity_status

                await transport.close()
                async with session.get(url) as response:
                    assert response.status == 200
                    lost = (await response.json())["connection"]
                assert lost["controlConnected"] is False
                assert lost["radioReady"] is False
        finally:
            await server.stop()


async def test_profile_without_identity_read_connects_unverified() -> None:
    config = load_rig(_RIGS_DIR / "ftx1.toml")
    del config.commands["get_id"]
    radio = YaesuCatRadio(
        _FAKE_CAT_DEVICE,
        profile=config,
        audio_driver=SimpleNamespace(stop_rx=AsyncMock(), stop_tx=AsyncMock()),
    )
    transport = FakeCatTransport([_IF_FRAME], device=_FAKE_CAT_DEVICE)
    radio._transport = transport

    await radio.connect()

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.UNVERIFIED
    assert identity.answered_id is None
    # No ID probe was possible; the IF seed is the first command.
    assert transport.queries[0] == "IF;"
    assert radio.connected is True


async def test_wrong_radio_answer_records_identity_mismatch_and_holds() -> None:
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID1234"])
    await radio.connect()

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.IDENTITY_MISMATCH
    assert identity.answered_id == "1234"
    assert radio.connected is False
    assert radio.radio_ready is False
    # No IF seeding, no writes of any kind for the wrong radio.
    assert "IF;" not in transport.queries
    assert transport.writes == []
    with pytest.raises(RadioConnectionError):
        await radio.set_freq(14_074_000)
    with pytest.raises(RadioConnectionError):
        await radio.get_freq()
    assert transport.writes == []
    assert transport.queries == ["ID;"]
    await radio.disconnect()


async def test_silent_radio_holds_no_response_without_false_connected() -> None:
    radio, transport = make_radio(expected_ids=("0840",))
    await radio.connect()  # must not raise on silence

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.NO_RESPONSE
    assert radio.connected is False
    assert radio.radio_ready is False
    assert transport.connect_calls == 1  # port stays open under the hold
    assert "IF;" not in transport.queries
    assert transport.writes == []
    task = radio._identity_reread_task
    assert task is not None and not task.done()
    await radio.disconnect()


async def test_malformed_id_answer_reads_as_no_response() -> None:
    # "ID08;" fails the profile's ``ID{model:04d};`` parse template.
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID08"])
    await radio.connect()

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.NO_RESPONSE
    assert identity.answered_id is None
    assert radio.connected is False
    await radio.disconnect()


async def test_transport_error_on_live_port_holds_no_response() -> None:
    radio, transport = make_radio(
        expected_ids=("0840",), answers=[CatTransportError("write failed: EIO")]
    )
    await radio.connect()

    identity = radio.connection_identity
    assert identity is not None
    assert identity.status is RadioIdentityStatus.NO_RESPONSE
    assert radio.connected is False
    assert transport.connected is True  # the live port is held, not reopened
    await radio.disconnect()


async def test_probe_with_dead_transport_raises_connection_error() -> None:
    radio, transport = make_radio(expected_ids=("0840",), open_port=False)
    with pytest.raises(RadioConnectionError):
        await radio.connect()

    assert radio.connection_identity is None
    assert radio.connected is False


# ---------------------------------------------------------------------------
# Gate mechanics: CHECKING reset, generation fence, re-read, disconnect
# ---------------------------------------------------------------------------


async def test_preopened_transport_still_requires_the_identity_query() -> None:
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID0840", _IF_FRAME])
    await transport.connect()  # the transport is open before any connect attempt

    await radio.connect()

    assert transport.queries == ["ID;", "IF;"]
    assert transport.connect_calls == 1  # the open stream is kept, not reopened
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.VERIFIED


@pytest.mark.parametrize("answers", [[], ["ID1234"]])
async def test_disconnect_does_not_release_commands_before_port_close(
    answers: list[str],
) -> None:
    radio, transport = make_radio(expected_ids=("0840",), answers=answers)
    await radio.connect()
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def stop_rx() -> None:
        stopping.set()
        await release.wait()

    radio._audio_driver.stop_rx = stop_rx
    task = asyncio.create_task(radio.disconnect())
    await stopping.wait()
    try:
        assert transport.connected
        # The real transport's setter clears the protocol reply's stamp as
        # soon as ``disconnect`` clears the frame stamp — before the port
        # closes. In the ``["ID1234"]`` case the ``ID;`` answer had set both.
        assert transport.close_calls == 0
        assert radio.last_valid_frame_monotonic is None
        assert transport.last_reply_monotonic is None
        assert not radio.connected
        with pytest.raises(RadioConnectionError):
            await radio.set_freq(14_074_000)
        assert transport.writes == []
    finally:
        release.set()
        await task


async def test_connect_resets_identity_to_checking_with_fresh_generation() -> None:
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID0840", _IF_FRAME])
    transport.probe_gate = asyncio.Event()
    generation_before = radio._identity_generation

    task = asyncio.create_task(radio.connect())
    assert await await_until(lambda: transport.queries == ["ID;"])

    assert radio._identity_generation == generation_before + 1
    gate_identity = radio.connection_identity
    assert gate_identity is not None
    assert gate_identity.status is RadioIdentityStatus.CHECKING
    assert radio.connected is False

    transport.probe_gate.set()
    await task
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.VERIFIED


@pytest.mark.timeout(30)
async def test_reread_reprobes_the_held_port_and_seeds_state_exactly_once(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    await radio.connect()
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

    transport.answers.append("ID0840")
    # The held port's re-read parks on ``asyncio.sleep`` (loop time), so the
    # installed virtual clock fires the probe deterministically — no wall wait.
    await virtual_clock.elapse(0.01)
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.VERIFIED
    await virtual_clock.elapse(0.05)  # let any stray double completion run

    # Same port: the re-read never reopens the serial port.
    assert transport.connect_calls == 1
    assert transport.queries.count("ID;") >= 2  # gate probe plus re-reads
    # State initialization (IF seeding) runs exactly once per generation.
    assert transport.queries.count("IF;") == 1
    assert radio.connected is True

    await radio.connect()  # idempotent while verified and connected
    assert transport.queries.count("IF;") == 1


async def test_mismatch_hold_reread_picks_up_the_expected_radio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID1234"])
    await radio.connect()
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.IDENTITY_MISMATCH

    transport.answers.append("ID0840")
    assert await await_until(
        lambda: (
            radio.connection_identity is not None
            and radio.connection_identity.status is RadioIdentityStatus.VERIFIED
        )
    )
    assert transport.connect_calls == 1  # no reopen while the wrong radio held it
    assert transport.queries.count("IF;") == 1
    assert radio.connected is True


async def test_disconnect_cancels_the_reread_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    await radio.connect()
    task = radio._identity_reread_task
    assert task is not None and not task.done()

    await radio.disconnect()
    await asyncio.sleep(0)  # let the cancellation land

    assert task.done()  # the loop swallows CancelledError like the Icom gate
    assert radio.connection_identity is None
    assert transport.close_calls == 1


async def test_stale_generation_task_exits_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    radio._connection_identity = RadioIdentity(
        status=RadioIdentityStatus.NO_RESPONSE, expected_model=radio.model
    )
    radio._identity_generation = 5
    radio._start_identity_reread()
    task = radio._identity_reread_task
    assert task is not None

    # A new link happened elsewhere: the old hold's completion is fenced out.
    radio._identity_generation = 6
    transport.answers.append("ID0840")

    assert await await_until(lambda: task.done())
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
    assert transport.queries == []


async def test_answer_that_outlives_its_generation_is_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    await transport.connect()  # hand-built hold: the port is live
    transport.answers.append("ID0840")

    def replug_during_probe() -> None:
        radio._identity_generation += 1  # disconnect/replug raced the probe

    transport.on_probe = replug_during_probe
    radio._connection_identity = RadioIdentity(
        status=RadioIdentityStatus.NO_RESPONSE, expected_model=radio.model
    )
    radio._start_identity_reread()
    task = radio._identity_reread_task
    assert task is not None

    assert await await_until(lambda: task.done())
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
    # The stale answer never seeded state on the new generation.
    assert "IF;" not in transport.queries


# ---------------------------------------------------------------------------
# Narrow POWER ON allowance (MOR-3064)
# ---------------------------------------------------------------------------


async def test_power_on_during_no_response_hold_writes_ps1_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    await radio.connect()
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

    await radio.set_powerstat(True)

    assert transport.writes == ["PS1;"]
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE
    await radio.disconnect()


async def test_power_off_during_no_response_hold_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    await radio.connect()

    with pytest.raises(RadioConnectionError):
        await radio.set_powerstat(False)
    assert transport.writes == []
    await radio.disconnect()


async def test_power_on_for_a_wrong_radio_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID1234"])
    await radio.connect()
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.IDENTITY_MISMATCH

    with pytest.raises(RadioConnectionError):
        await radio.set_powerstat(True)
    assert transport.writes == []
    await radio.disconnect()


async def test_set_powerstat_takes_the_normal_path_once_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID0840", _IF_FRAME])
    await radio.connect()

    await radio.set_powerstat(True)

    assert transport.writes == ["PS1;"]
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.VERIFIED


# ---------------------------------------------------------------------------
# Shared hold predicate / composition surface
# ---------------------------------------------------------------------------


async def test_serial_identity_hold_predicate_reads_the_yaesu_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, _transport = make_radio(expected_ids=("0840",))
    assert serial_identity_hold(radio) is None  # identity None: no hold

    await radio.connect()
    assert serial_identity_hold(radio) is RadioIdentityStatus.NO_RESPONSE

    _transport.answers.append("ID0840")
    assert await await_until(
        lambda: (
            radio.connection_identity is not None
            and radio.connection_identity.status is RadioIdentityStatus.VERIFIED
        )
    )
    assert radio.connected is True
    assert serial_identity_hold(radio) is None  # answered: the hold is gone
