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
from unittest.mock import AsyncMock

import aiohttp
import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import (
    CatCommandRejected,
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
from rigplane.core.serial_health import SerialLinkHealth
from rigplane.core.serial_open import SerialOpenOsError
from rigplane.exceptions import ConnectionError as RadioConnectionError
from rigplane.rig_loader import load_rig
from rigplane.testing.timing import await_until
from rigplane.web.runtime_helpers import connection_reply_stamp
from rigplane.web.server import WebConfig, WebServer

_RIGS_DIR = Path(__file__).parents[1] / "rigs"
# Bench-measured FTX-1 IF; frame (see tests/test_ftx1_radio.py,
# TestGetIfStatus.MEASURED_FRAME) — used verbatim so the seed assertions
# ride on a frame the parser is already known to accept.
_IF_FRAME = "IF00000014228000+000000200003"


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
    answer resolves, so a test can mutate the radio mid-probe.

    Reply evidence keeps the real transport's rules: a returned answer or a
    ``CatCommandRejected`` entry (the radio answered ``?;``) is a reply and
    stamps ``last_reply_monotonic``; a timeout is not; ``connect`` and
    ``close`` clear the stamp; ``SerialLinkHealth.TIMEOUT_THRESHOLD``
    timeouts in a row without a returned answer make ``no_reply``.
    """

    def __init__(
        self,
        answers: Sequence[str | Exception] = (),
        *,
        open_port: bool = True,
    ) -> None:
        self.connected = False
        self._writer: object | None = None
        self.stats = SimpleNamespace(reconnects=0)
        self.last_valid_frame_monotonic: float | None = None
        self._last_reply_monotonic: float | None = None
        self._consecutive_timeouts = 0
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
        return self.connected

    @property
    def last_reply_monotonic(self) -> float | None:
        """Latest reply time, or ``None`` until one arrives in this open."""
        return self._last_reply_monotonic

    @property
    def no_reply(self) -> bool:
        """``TIMEOUT_THRESHOLD`` timeouts in a row, no returned answer between."""
        return self._consecutive_timeouts >= SerialLinkHealth.TIMEOUT_THRESHOLD

    def bind_provider_generation(self, _capture: Callable[[], int]) -> None:
        """Accept the poller's binding; scripted exchanges resolve inline."""

    def set_baudrate(self, baudrate: int) -> bool:
        """``YaesuCatTransport.set_baudrate`` on a port with no pyserial object.

        Closed, the rate is remembered for the open; open, it cannot be
        retuned — so the connect-time baud search (MOR-4207) asks nothing
        more and these pins keep their one ``ID;`` per connect.
        """
        if self.connected:
            return False
        self.baudrate = baudrate
        return True

    async def connect(self) -> None:
        self.connect_calls += 1
        self._last_reply_monotonic = None
        if self.open_port:
            self.connected = True
            self._writer = object()

    async def close(self) -> None:
        self.close_calls += 1
        self.connected = False
        self._writer = None
        self.last_valid_frame_monotonic = None
        self._last_reply_monotonic = None

    async def query(self, command: str, **_: object) -> str:
        self.queries.append(command)
        if not self.connected:
            raise CatTransportError("Transport not connected")
        if command == "ID;":
            if self.on_probe is not None:
                self.on_probe()
            if self.probe_gate is not None:
                await self.probe_gate.wait()
        if not self.answers:
            self._consecutive_timeouts += 1
            raise CatTimeoutError(f"Read timeout waiting for {command!r}")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            if isinstance(answer, CatCommandRejected):
                self._last_reply_monotonic = time.monotonic()
            raise answer
        self._consecutive_timeouts = 0
        self._last_reply_monotonic = time.monotonic()
        return answer

    async def write(self, command: str, **_: object) -> None:
        self.writes.append(command)
        if not self.connected:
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
    radio = YaesuCatRadio("/dev/fake-cat", profile=config, audio_driver=driver)
    transport = FakeCatTransport(answers, open_port=open_port)
    radio._transport = transport
    return radio, transport


def _fast_reread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(YaesuCatRadio, "_IDENTITY_REREAD_BACKOFF_S", (0.01,))
    monkeypatch.setattr(YaesuCatRadio, "_IDENTITY_REREAD_STEADY_S", 0.01)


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
    assert {"connected", "last_reply_monotonic", "serial_open_os_error"} <= expected
    fake = FakeCatTransport()
    missing = sorted(name for name in expected if not hasattr(fake, name))
    assert missing == [], f"FakeCatTransport lacks real-transport attributes: {missing}"


async def test_fake_cat_transport_reply_evidence_follows_the_real_transport() -> None:
    transport = FakeCatTransport(["ID0840", CatCommandRejected("ID;")])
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

    # A rejection is the radio answering ``?;``: a reply, as in the real transport.
    with pytest.raises(CatCommandRejected):
        await transport.query("ID;")
    assert transport.last_reply_monotonic is not None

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
    assert silent.last_reply_monotonic is None

    with pytest.raises(CatTimeoutError):
        await silent.query("FA;")
    assert silent.no_reply is True

    # A returned answer is the real transport's ``record_response()``.
    silent.answers.append("FA14228000;")
    assert await silent.query("FA;") == "FA14228000;"
    assert silent.no_reply is False


async def test_radio_over_the_fake_is_a_reply_observable_on_every_python() -> None:
    """The MOR-5122 read: ``connection_reply_stamp`` runs the radio's
    ``last_reply_monotonic`` property. Over the unfixed fake it raised on
    Python 3.12 and answered ``None`` on 3.11 (the ``hasattr`` branch)."""
    radio, transport = make_radio(expected_ids=("0840",), answers=["ID0840", _IF_FRAME])
    assert connection_reply_stamp(radio) is None
    async with radio:
        assert isinstance(radio, ReplyObservable)
        assert transport.last_reply_monotonic is not None
        assert connection_reply_stamp(radio) is not None
        await transport.close()
        assert connection_reply_stamp(radio) is None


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
        try:
            await server.start()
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
        "/dev/fake-cat",
        profile=config,
        audio_driver=SimpleNamespace(stop_rx=AsyncMock(), stop_tx=AsyncMock()),
    )
    transport = FakeCatTransport([_IF_FRAME])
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
    transport.connected = True

    await radio.connect()

    assert transport.queries == ["ID;", "IF;"]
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


async def test_reread_reprobes_the_held_port_and_seeds_state_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_reread(monkeypatch)
    radio, transport = make_radio(expected_ids=("0840",))
    await radio.connect()
    assert radio.connection_identity is not None
    assert radio.connection_identity.status is RadioIdentityStatus.NO_RESPONSE

    transport.answers.append("ID0840")
    assert await await_until(
        lambda: (
            radio.connection_identity is not None
            and radio.connection_identity.status is RadioIdentityStatus.VERIFIED
        )
    )
    await asyncio.sleep(0.05)  # let any stray double completion run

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
    transport.connected = True  # hand-built hold: the port is live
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
