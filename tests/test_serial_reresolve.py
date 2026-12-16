"""Serial device re-resolution on reconnect by USB identity (MOR-5664).

After a mid-session USB serial drop the adapter can re-enumerate onto
another node (Linux hands it the next free ``/dev/ttyUSB*``); a
reconnect loop that reopens the stored node forever never recovers.
These tests pin the shared mechanism (``backends/serial_reresolve.py``)
through the two serial backends that use it — the Yaesu CAT transport
and the Icom CI-V serial base — against a fake serial open and a fake
port listing, with no real sleeps (``virtual_clock`` drives the
transport's cooldown and reopen delay):

- a re-enumerated adapter (old node fails, same identity on a new node)
  recovers inside one reconnect episode;
- a node whose identity does not match is never opened;
- a dual-port adapter's second node (same serial, another interface) is
  never picked — the ``location`` narrows to the interface the session
  used;
- matches that cannot be told apart keep the old path (and log it);
- a port that opens but stays silent never becomes ready, and only
  after several silent reopens is the identity re-resolved.
"""

from __future__ import annotations

import errno
import logging
from typing import Any

import pytest

import rigplane.backends.serial_reresolve as serial_reresolve
import rigplane.backends.yaesu_cat.transport as _yaesu_transport_module
from rigplane.backends.discovery import SerialPortCandidate
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.yaesu_cat.transport import CatTransportError, YaesuCatTransport
from rigplane.testing.timing import VirtualClock

from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver
from test_yaesu_cat_transport import FakeStreamReader, FakeStreamWriter

_OLD = "/dev/ttyUSB0"
_NEW = "/dev/ttyUSB1"
_THIRD = "/dev/ttyUSB2"
_FTX1_RESPONSE = b"FA014074000;"


def _candidate(
    device: str,
    *,
    serial: str | None = "SN-FTX1",
    vid: int | None = 0x0403,
    pid: int | None = 0x6001,
    location: str | None = "1-2:1.0",
) -> SerialPortCandidate:
    return SerialPortCandidate(
        device=device,
        description="",
        hwid=None,
        vid=vid,
        pid=pid,
        serial_number=serial,
        location=location,
    )


class _FakeSerialOpen:
    """Fake ``open_serial_port``: missing nodes raise ENOENT, others open.

    ``attempted`` records every open call, opened or refused — the order
    and the set of nodes tried is the evidence that a non-matching node
    was never opened.
    """

    def __init__(self) -> None:
        self.attempted: list[str] = []
        self.missing: set[str] = set()
        self.responses: dict[str, list[bytes]] = {}

    async def open(self, url: str, *, baudrate: int, **kwargs: Any) -> Any:
        self.attempted.append(url)
        if url in self.missing:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", url)
        return FakeStreamReader(list(self.responses.get(url, []))), FakeStreamWriter()


def _yaesu_transport(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: VirtualClock,
    topology: list[SerialPortCandidate],
    fake: _FakeSerialOpen,
) -> YaesuCatTransport:
    """The real transport over the fake open + fake port listing."""
    virtual_clock.scope_to(monkeypatch, _yaesu_transport_module)
    monkeypatch.setattr(_yaesu_transport_module, "open_serial_port", fake.open)
    return YaesuCatTransport(
        device=_OLD,
        _enumerate_serial_ports_fn=lambda: list(topology),
    )


async def _reconnect(transport: YaesuCatTransport, clock: VirtualClock) -> None:
    """One reconnect episode, past the transport's cooldown."""
    await clock.elapse(3.0)  # > _RECONNECT_COOLDOWN
    await transport.reconnect()


@pytest.mark.asyncio
async def test_yaesu_reconnect_reresolves_renumerated_node(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old node fails to open; the same USB identity sits on a new node."""
    topology = [_candidate(_OLD)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()
    assert transport.device == _OLD
    assert transport._serial_port_identity is not None  # noqa: SLF001
    assert transport._serial_port_identity.serial_number == "SN-FTX1"  # noqa: SLF001

    # The USB drop: the old node is gone, the adapter re-enumerated.
    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001
    topology[:] = [_candidate(_NEW)]
    fake.responses[_NEW] = [_FTX1_RESPONSE]

    await _reconnect(transport, virtual_clock)

    # One episode recovered: the failed open of the old node, then the
    # re-resolved node — nothing else was ever attempted.
    assert fake.attempted == [_OLD, _OLD, _NEW]
    assert transport.device == _NEW
    assert transport.stats.reconnect_episodes == 1
    response = await transport.query("FA;")
    response.record_response()
    assert transport.connected is True
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_reconnect_never_opens_a_non_matching_node(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node whose serial number differs is another radio: never opened."""
    topology = [_candidate(_OLD)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001
    topology[:] = [_candidate(_NEW, serial="SN-OTHER")]

    with pytest.raises(CatTransportError):
        await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD]  # _NEW was never attempted
    assert transport.device == _OLD
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_dual_port_adapter_picks_the_same_interface(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same serial on two nodes: the captured location picks the interface."""
    topology = [_candidate(_OLD)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001
    topology[:] = [
        _candidate(_NEW, location="1-2:1.1"),  # the adapter's OTHER interface
        _candidate(_THIRD, location="1-2:1.0"),  # the one the session used
    ]
    fake.responses[_THIRD] = [_FTX1_RESPONSE]

    await _reconnect(transport, virtual_clock)

    assert _NEW not in fake.attempted  # the other interface was never opened
    assert transport.device == _THIRD
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_ambiguous_match_keeps_the_old_path(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two indistinguishable matches: keep the old node and report it."""
    # No location anywhere (a host that does not surface it): two nodes
    # with the same serial number cannot be told apart.
    topology = [_candidate(_OLD, location=None)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001
    topology[:] = [
        _candidate(_NEW, location=None),
        _candidate(_THIRD, location=None),
    ]

    with caplog.at_level(logging.WARNING, logger="rigplane.backends.serial_reresolve"):
        with pytest.raises(CatTransportError):
            await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD]  # neither candidate was opened
    assert transport.device == _OLD
    assert any(
        "cannot be told apart" in record.getMessage() for record in caplog.records
    )
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_silent_reopen_never_ready_then_reresolves(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A present-but-silent port reopens without becoming ready; after
    several silent reopens the identity is re-resolved and recovers."""
    topology = [_candidate(_OLD)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    # The radio stops answering (link health crosses the no-reply rule).
    transport._link_health.observe_poll(  # noqa: SLF001
        now=virtual_clock(),
        pending=False,
        timeout_delta=3,
        answer_window=1.0,
        watchdog_interval=0.0,
    )
    assert transport.no_reply is True

    # Three silent reopens: the old node opens but never answers — the
    # transport never reports ready and the device is not switched yet.
    for _ in range(3):
        await _reconnect(transport, virtual_clock)
        assert transport.io_available is True
        assert transport.connected is False  # silent-but-open is never ready
        assert transport.device == _OLD
    assert fake.attempted == [_OLD] * 4

    # The adapter had in fact re-enumerated; the old node is a silent
    # leftover handle. The next reconnect re-resolves by identity.
    topology[:] = [_candidate(_NEW)]
    fake.responses[_NEW] = [_FTX1_RESPONSE]

    await _reconnect(transport, virtual_clock)

    assert transport.device == _NEW
    response = await transport.query("FA;")
    response.record_response()
    assert transport.connected is True
    # All retries were one continuous loss episode.
    assert transport.stats.reconnect_episodes == 1
    await transport.close()


# ---------------------------------------------------------------------------
# The Icom CI-V serial backend shares the same resolver (MOR-1453's
# rediscovery routes its PRIMARY identity match through it).
# ---------------------------------------------------------------------------


def _spy_shared_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[object, str]]:
    calls: list[tuple[object, str]] = []
    real = serial_reresolve.resolve_serial_port_by_identity

    def spy(identity: Any, current_device: str, candidates: Any) -> Any:
        calls.append((identity, current_device))
        return real(identity, current_device, candidates)

    monkeypatch.setattr(serial_reresolve, "resolve_serial_port_by_identity", spy)
    return calls


@pytest.mark.asyncio
async def test_icom_soft_reconnect_reresolves_through_the_shared_resolver(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CI-V backend re-resolves a renumbered node via serial_reresolve."""
    calls = _spy_shared_resolver(monkeypatch)
    old_path = tmp_path / "cu.usbserial-1420"
    old_path.write_text("")
    new_path = tmp_path / "cu.usbserial-9931"

    topology = {"candidates": [_candidate(str(old_path))]}
    link = _FakeSerialCivLink()
    audio = _FakeUsbAudioDriver()
    radio = Icom7610SerialRadio(
        device=str(old_path),
        civ_link=link,
        audio_driver=audio,
        reconnect_glob=str(tmp_path / "cu.usbserial*"),
        _enumerate_serial_ports_fn=lambda: list(topology["candidates"]),
    )
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # deterministic: no background tick
    try:
        assert radio._serial_hw_identity == ("SN-FTX1", 0x0403, 0x6001)  # noqa: SLF001

        link.connected = False
        link.ready = False
        link.healthy = False
        old_path.unlink()
        new_path.write_text("")
        topology["candidates"] = [_candidate(str(new_path))]

        await radio.soft_reconnect()

        assert calls, "the Icom backend must resolve through serial_reresolve"
        assert radio._serial_device == str(new_path)  # noqa: SLF001
        assert link.device_history == [str(new_path)]
        assert audio.serial_port_history == [str(new_path)]
        assert radio.radio_ready is True
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_icom_ambiguous_match_keeps_the_old_path(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two indistinguishable matches: the CI-V backend keeps the old node."""
    _spy_shared_resolver(monkeypatch)
    old_path = tmp_path / "cu.usbserial-1420"
    old_path.write_text("")

    topology = {"candidates": [_candidate(str(old_path), location=None)]}
    link = _FakeSerialCivLink()
    radio = Icom7610SerialRadio(
        device=str(old_path),
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
        reconnect_glob=str(tmp_path / "cu.usbserial*"),
        _enumerate_serial_ports_fn=lambda: list(topology["candidates"]),
    )
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # noqa: SLF001
    try:
        link.connected = False
        link.ready = False
        link.healthy = False
        old_path.unlink()
        neighbor = tmp_path / "cu.usbserial-9931"
        twin = tmp_path / "cu.usbserial-4471"
        neighbor.write_text("")
        twin.write_text("")
        topology["candidates"] = [
            _candidate(str(neighbor), location=None),
            _candidate(str(twin), location=None),
        ]

        with caplog.at_level(
            logging.WARNING, logger="rigplane.backends.serial_reresolve"
        ):
            await radio.soft_reconnect()

        # Ambiguity kept the old path: the link was never rebound and no
        # candidate node was adopted.
        assert radio._serial_device == str(old_path)  # noqa: SLF001
        assert link.device_history == []
        assert any(
            "cannot be told apart" in record.getMessage() for record in caplog.records
        )
    finally:
        await radio.disconnect()
