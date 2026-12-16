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
  used, and while the current node is still enumerated the session does
  not move at all;
- a dual-port adapter on a host without interface suffixes (macOS)
  never switches: the sibling cannot be told apart;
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
from rigplane.core.exceptions import ConnectionError as RigplaneConnectionError
from rigplane.testing.timing import VirtualClock

from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver
from test_yaesu_cat_transport import FakeStreamReader, FakeStreamWriter

_OLD = "/dev/ttyUSB0"
_NEW = "/dev/ttyUSB1"
_THIRD = "/dev/ttyUSB2"
_FOURTH = "/dev/ttyUSB3"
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
# A dual-port USB adapter (CP2105, as on the Yaesu FTX-1): both nodes carry
# the SAME serial number, so the serial number alone would move the session
# to the adapter's other interface.
# ---------------------------------------------------------------------------

_IFACE_0 = "1-2:1.0"  # the interface the session uses
_IFACE_1 = "1-2:1.1"  # the adapter's other interface


def _go_silent(transport: YaesuCatTransport, clock: VirtualClock) -> None:
    """The radio stops answering (link health crosses the no-reply rule)."""
    transport._link_health.observe_poll(  # noqa: SLF001
        now=clock(),
        pending=False,
        timeout_delta=3,
        answer_window=1.0,
        watchdog_interval=0.0,
    )
    assert transport.no_reply is True


@pytest.mark.asyncio
async def test_yaesu_dual_port_current_node_fails_to_open_never_opens_sibling(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The current node is still enumerated but fails to open: the only
    other node with this serial number is the sibling interface."""
    topology = [
        _candidate(_OLD, location=_IFACE_0),
        _candidate(_NEW, location=_IFACE_1),
    ]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001

    with pytest.raises(CatTransportError):
        await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD]  # the sibling was never opened
    assert transport.device == _OLD
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_dual_port_radio_silent_keeps_the_path(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The radio is powered off: its node opens and stays silent across
    more reopens than the silent-reopen rule waits. The path never moves
    to the sibling interface."""
    topology = [
        _candidate(_OLD, location=_IFACE_0),
        _candidate(_NEW, location=_IFACE_1),
    ]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()
    _go_silent(transport, virtual_clock)

    for _ in range(5):  # > _RERESOLVE_AFTER_SILENT_REOPENS
        await _reconnect(transport, virtual_clock)
        assert transport.device == _OLD

    assert fake.attempted == [_OLD] * 6
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_dual_port_reenumeration_waits_for_our_interface(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both old nodes are gone (Linux re-enumeration). While only the
    sibling interface has come back the old path is kept; once our
    interface is back, it is the one opened."""
    topology = [
        _candidate(_OLD, location=_IFACE_0),
        _candidate(_THIRD, location=_IFACE_1),
    ]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.update({_OLD, _THIRD})
    transport._link_health.record_failure()  # noqa: SLF001
    # The kernel brings the interfaces up one after the other.
    topology[:] = [_candidate(_NEW, location=_IFACE_1)]
    with pytest.raises(CatTransportError):
        await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD]  # the sibling was never opened
    assert transport.device == _OLD

    topology.append(_candidate(_FOURTH, location=_IFACE_0))
    fake.responses[_FOURTH] = [_FTX1_RESPONSE]
    await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD, _OLD, _FOURTH]
    assert transport.device == _FOURTH
    response = await transport.query("FA;")
    response.record_response()
    assert transport.connected is True
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_dual_port_macos_never_switches_to_the_sibling(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No interface suffix anywhere (macOS): the sibling cannot be told
    from our node, so the session never switches — not even to the only
    match."""
    topology = [_candidate(_OLD, location=None), _candidate(_THIRD, location=None)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001
    topology[:] = [_candidate(_THIRD, location=None)]

    with pytest.raises(CatTransportError):
        await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD]
    assert transport.device == _OLD
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_other_adapters_node_never_keeps_the_session(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old node name is now another adapter's and fails to open: its
    being enumerated is no reason to stay (the identity differs), and the
    radio is recovered on its own node."""
    topology = [_candidate(_OLD, location=_IFACE_0)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    fake.missing.add(_OLD)
    transport._link_health.record_failure()  # noqa: SLF001
    topology[:] = [
        _candidate(_OLD, serial="SN-OTHER", location="1-7:1.0"),
        _candidate(_NEW, location=_IFACE_0),
    ]
    fake.responses[_NEW] = [_FTX1_RESPONSE]

    await _reconnect(transport, virtual_clock)

    assert fake.attempted == [_OLD, _OLD, _NEW]
    assert transport.device == _NEW
    await transport.close()


@pytest.mark.asyncio
async def test_yaesu_other_adapters_node_opens_silent_then_recovers(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old node name is now another adapter's and opens (silently):
    the radio's own identity is kept, so the silent-reopen rule finds
    the radio on its new node instead of looking for the wrong adapter."""
    topology = [_candidate(_OLD, location=_IFACE_0)]
    fake = _FakeSerialOpen()
    transport = _yaesu_transport(monkeypatch, virtual_clock, topology, fake)
    await transport.connect()

    topology[:] = [
        _candidate(_OLD, serial="SN-OTHER", location="1-7:1.0"),
        _candidate(_NEW, location=_IFACE_0),
    ]
    fake.responses[_NEW] = [_FTX1_RESPONSE]
    _go_silent(transport, virtual_clock)

    for _ in range(3):  # the silent reopens before the re-resolve
        await _reconnect(transport, virtual_clock)
        assert transport.device == _OLD  # opens, but never becomes ready
        assert transport.connected is False

    await _reconnect(transport, virtual_clock)

    assert transport.device == _NEW
    response = await transport.query("FA;")
    response.record_response()
    assert transport.connected is True
    identity = transport._serial_port_identity  # noqa: SLF001
    assert identity is not None and identity.serial_number == "SN-FTX1"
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


def _icom_radio(
    tmp_path: Any,
    old_path: Any,
    topology: dict[str, list[SerialPortCandidate]],
    *,
    link: _FakeSerialCivLink | None = None,
) -> tuple[Icom7610SerialRadio, _FakeSerialCivLink]:
    """A CI-V radio on *old_path* over the fake port listing."""
    link = link or _FakeSerialCivLink()
    radio = Icom7610SerialRadio(
        device=str(old_path),
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
        reconnect_glob=str(tmp_path / "cu.usbserial*"),
        _enumerate_serial_ports_fn=lambda: list(topology["candidates"]),
    )
    return radio, link


async def _icom_soft_reconnect(
    radio: Icom7610SerialRadio, link: _FakeSerialCivLink
) -> None:
    """One soft reconnect of a link that dropped."""
    link.connected = False
    link.ready = False
    link.healthy = False
    await radio.soft_reconnect()


@pytest.mark.asyncio
async def test_icom_dual_port_reenumeration_waits_for_our_interface(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both old nodes are gone (Linux re-enumeration). While only the
    sibling interface has come back the old path is kept (and cannot be
    opened); once our interface is back, the link is rebound to it."""
    _spy_shared_resolver(monkeypatch)
    old_path = tmp_path / "cu.usbserial-1420"
    twin_path = tmp_path / "cu.usbserial-1421"
    old_path.write_text("")
    twin_path.write_text("")
    topology = {
        "candidates": [
            _candidate(str(old_path), location=_IFACE_0),
            _candidate(str(twin_path), location=_IFACE_1),
        ]
    }
    # The vanished path cannot be opened: the first reconnect (the
    # link's second connect) fails like a real one would.
    radio, link = _icom_radio(
        tmp_path, old_path, topology, link=_FakeSerialCivLink(fail_connect_calls={2})
    )
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # noqa: SLF001  deterministic
    try:
        old_path.unlink()
        twin_path.unlink()
        new_sibling = tmp_path / "cu.usbserial-9931"
        new_sibling.write_text("")
        topology["candidates"] = [_candidate(str(new_sibling), location=_IFACE_1)]

        with pytest.raises(RigplaneConnectionError, match="Failed to reconnect"):
            await _icom_soft_reconnect(radio, link)

        assert radio._serial_device == str(old_path)  # noqa: SLF001
        assert link.device_history == []

        our_new_path = tmp_path / "cu.usbserial-4471"
        our_new_path.write_text("")
        topology["candidates"].append(_candidate(str(our_new_path), location=_IFACE_0))

        await _icom_soft_reconnect(radio, link)

        assert radio._serial_device == str(our_new_path)  # noqa: SLF001
        assert link.device_history == [str(our_new_path)]
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_icom_dual_port_macos_never_switches_to_the_sibling(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No interface suffix anywhere (macOS): the sibling cannot be told
    from our node, so the CI-V link is never rebound — not even to the
    only match."""
    _spy_shared_resolver(monkeypatch)
    old_path = tmp_path / "cu.usbserial-1420"
    twin_path = tmp_path / "cu.usbserial-1421"
    old_path.write_text("")
    twin_path.write_text("")
    topology = {
        "candidates": [
            _candidate(str(old_path), location=None),
            _candidate(str(twin_path), location=None),
        ]
    }
    radio, link = _icom_radio(
        tmp_path, old_path, topology, link=_FakeSerialCivLink(fail_connect_calls={2})
    )
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # noqa: SLF001  deterministic
    try:
        old_path.unlink()
        topology["candidates"] = [_candidate(str(twin_path), location=None)]

        with pytest.raises(RigplaneConnectionError, match="Failed to reconnect"):
            await _icom_soft_reconnect(radio, link)

        assert radio._serial_device == str(old_path)  # noqa: SLF001
        assert link.device_history == []
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_icom_keeps_the_current_node_while_it_still_is_the_match(
    tmp_path: Any,
) -> None:
    """The current node is still there and still ours (its dual-port
    sibling too): a soft reconnect keeps it and binds nothing else."""
    old_path = tmp_path / "cu.usbserial-1420"
    twin_path = tmp_path / "cu.usbserial-1421"
    old_path.write_text("")
    twin_path.write_text("")
    topology = {
        "candidates": [
            _candidate(str(old_path), location=_IFACE_0),
            _candidate(str(twin_path), location=_IFACE_1),
        ]
    }
    radio, link = _icom_radio(tmp_path, old_path, topology)
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # noqa: SLF001  deterministic
    try:
        await _icom_soft_reconnect(radio, link)

        assert radio._serial_device == str(old_path)  # noqa: SLF001
        assert link.device_history == []
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_icom_recovers_onto_our_node_beside_another_adapter(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old node is gone; another adapter's node and ours are both
    enumerated: ours (same identity, same interface) is the one adopted."""
    _spy_shared_resolver(monkeypatch)
    old_path = tmp_path / "cu.usbserial-1420"
    old_path.write_text("")
    topology = {"candidates": [_candidate(str(old_path), location=_IFACE_0)]}
    radio, link = _icom_radio(tmp_path, old_path, topology)
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # noqa: SLF001  deterministic
    try:
        old_path.unlink()
        other_path = tmp_path / "cu.usbserial-9930"  # sorts before ours
        our_new_path = tmp_path / "cu.usbserial-9931"
        other_path.write_text("")
        our_new_path.write_text("")
        topology["candidates"] = [
            _candidate(str(other_path), serial="SN-OTHER", location="1-7:1.0"),
            _candidate(str(our_new_path), location=_IFACE_0),
        ]

        await _icom_soft_reconnect(radio, link)

        assert radio._serial_device == str(our_new_path)  # noqa: SLF001
        assert link.device_history == [str(our_new_path)]
    finally:
        await radio.disconnect()
