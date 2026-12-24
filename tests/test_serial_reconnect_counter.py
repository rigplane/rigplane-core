"""Episode counting for serial-link reconnects.

Pins the serial CI-V episode counter
(``backends/_icom_serial_base.py: _IcomSerialRadioBase``), the Yaesu CAT
episode counter (``backends/yaesu_cat/transport.py: TransportStats``,
exposed as ``backends/yaesu_cat/radio.py: YaesuCatRadio``), and how
``web/server.py: WebServer._runtime_process_payload`` serves them as
``process.reconnectsTotal``. One loss of a working link is one episode;
retries inside it do not recount.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.yaesu_cat import transport as _yaesu_transport_module
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.exceptions import ConnectionError
from rigplane.types import AudioCodec
from rigplane.web.server import WebConfig, WebServer

from test_audio_session_health import _FakeWriter, _response_json
from test_icom7610_serial_radio import _FakeSerialCivLink, _FakeUsbAudioDriver
from test_yaesu_audio import FakeAudioDriver
from test_yaesu_cat_transport import FakeStreamReader, FakeStreamWriter


def _serial_radio() -> tuple[Ic7300SerialRadio, _FakeSerialCivLink]:
    link = _FakeSerialCivLink(model_id=0x94)
    radio = Ic7300SerialRadio(
        device="/dev/ttyUSB-fake",
        civ_link=link,
        audio_driver=_FakeUsbAudioDriver(),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        # Hermetic on any host: no OS enumeration, so no real port is probed.
        _enumerate_serial_ports_fn=lambda: [],
    )
    return radio, link


async def _connect_without_watchdog(radio: Ic7300SerialRadio) -> None:
    await radio.connect()
    await radio._stop_civ_data_watchdog()  # noqa: SLF001


def _break_link(link: _FakeSerialCivLink) -> None:
    link.ready = False
    link.healthy = False


async def _runtime_process(srv: WebServer) -> dict[str, Any]:
    writer = _FakeWriter()
    await srv._handle_http(writer, "GET", "/api/v1/runtime")  # noqa: SLF001
    status, data = _response_json(writer)
    assert status == 200
    return data["process"]


def _serial_shaped_radio(**extra: Any) -> SimpleNamespace:
    return SimpleNamespace(
        model="IC-7300",
        backend_id="icom_serial",
        connected=True,
        control_connected=True,
        radio_ready=True,
        capabilities=set(),
        set_reconnect_status_callback=lambda callback: None,
        **extra,
    )


@pytest.mark.asyncio
async def test_serial_declare_then_retries_count_one_episode() -> None:
    """The watchdog declares link-down, then retries recovery in-episode."""
    radio, link = _serial_radio()
    await _connect_without_watchdog(radio)
    try:
        assert radio.serial_reconnects_total == 0
        await radio._declare_serial_link_down()  # noqa: SLF001
        assert radio.serial_reconnects_total == 1
        _break_link(link)
        for _ in range(2):
            await radio.soft_reconnect()
        assert radio.serial_reconnects_total == 1
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_serial_recovery_keeps_a_key_issued_after_the_link_loss() -> None:
    """MOR-6296: the reopen that follows a declared link loss starts a new
    provider generation; a client that re-claimed in between keeps its key."""
    radio, link = _serial_radio()
    await _connect_without_watchdog(radio)
    server = WebServer(radio, WebConfig(radio_model="IC-7300"))
    try:
        await radio._declare_serial_link_down()  # noqa: SLF001
        _break_link(link)
        controller = server._controller  # noqa: SLF001
        key = controller.acquire("browser")["controller_key"]
        before = server.command_state_store.provider_generation
        await radio.soft_reconnect()
        assert server.command_state_store.provider_generation > before
        assert controller.attach(key, "primary", "phone").primary
    finally:
        server._controller.revoke()  # noqa: SLF001
        await server._controller.settle()  # noqa: SLF001
        await radio.disconnect()


@pytest.mark.asyncio
async def test_serial_two_separate_losses_count_two() -> None:
    """The link worked again between losses, so each loss is an episode."""
    radio, link = _serial_radio()
    await _connect_without_watchdog(radio)
    try:
        for _ in range(2):
            _break_link(link)
            await radio.soft_reconnect()
            assert radio.connected is True
        assert radio.serial_reconnects_total == 2
        assert type(radio.serial_reconnects_total) is int
    finally:
        await radio.disconnect()


@pytest.mark.asyncio
async def test_serial_retries_inside_one_loss_count_once() -> None:
    """Failed reopen attempts keep the RECONNECTING state: still one episode."""
    radio, link = _serial_radio()
    await _connect_without_watchdog(radio)
    _break_link(link)
    link._fail_connect = OSError("port gone")  # noqa: SLF001
    try:
        with pytest.raises(ConnectionError):
            await radio.soft_reconnect()
        assert radio.serial_reconnects_total == 1
        with pytest.raises(ConnectionError):
            await radio.soft_reconnect()
        assert radio.serial_reconnects_total == 1
    finally:
        link._fail_connect = None  # noqa: SLF001
        await radio.disconnect()


@pytest.mark.asyncio
async def test_serial_user_connect_from_disconnected_counts_zero() -> None:
    """A ``soft_reconnect()`` after a user disconnect is no episode."""
    radio, link = _serial_radio()
    await _connect_without_watchdog(radio)
    await radio.disconnect()
    assert radio.connected is False
    try:
        _break_link(link)
        await radio.soft_reconnect()
        assert radio.serial_reconnects_total == 0
    finally:
        await radio.disconnect()


def _yaesu_radio() -> YaesuCatRadio:
    return YaesuCatRadio(
        "/dev/null",
        profile="ftx1",
        audio_driver=FakeAudioDriver(),  # type: ignore[arg-type]
    )


def _yaesu_fake_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the real ``YaesuCatTransport.connect`` a silent radio.

    Patches the module-level ``open_serial_port`` the transport calls with
    the existing ``FakeStreamReader``/``FakeStreamWriter`` pair from the
    transport tests — the port opens, but the radio never answers.
    """

    async def _fake_open(url: str, *, baudrate: int, **kwargs: Any) -> Any:
        return FakeStreamReader([]), FakeStreamWriter()

    monkeypatch.setattr(_yaesu_transport_module, "open_serial_port", _fake_open)


async def _yaesu_reconnect(transport: Any) -> None:
    """Run one real transport reconnect (close, port reopen, cooldown)."""
    transport._last_reconnect = 0.0  # noqa: SLF001  # bypass the cooldown
    await transport.reconnect()


def _yaesu_lose_link(transport: Any) -> None:
    for _ in range(5):  # the transport's reconnect threshold
        transport._stats.record_error("fixture disconnect")  # noqa: SLF001


@pytest.mark.asyncio
async def test_yaesu_reconnect_episodes_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reopened port alone never closes the episode; an exchange does."""
    radio = _yaesu_radio()
    assert radio.serial_reconnects_total == 0
    transport = radio._transport  # noqa: SLF001
    _yaesu_fake_open(monkeypatch)

    _yaesu_lose_link(transport)
    await _yaesu_reconnect(transport)
    assert radio.serial_reconnects_total == 1
    assert transport.stats.reconnects == 1

    # The port reopened but the radio stayed silent — no exchange ran, so
    # the retry stays inside the same episode while attempts advance.
    _yaesu_lose_link(transport)
    await _yaesu_reconnect(transport)
    assert transport.stats.reconnects == 2
    assert radio.serial_reconnects_total == 1

    # One successful exchange closes the episode, so the next loss opens
    # a new one.
    transport._reader = FakeStreamReader([b"FA014074000;"])  # noqa: SLF001
    assert await transport.query("FA;") == "FA014074000"
    _yaesu_lose_link(transport)
    await _yaesu_reconnect(transport)
    assert radio.serial_reconnects_total == 2


@pytest.mark.parametrize(
    ("total", "expected"),
    [(0, 0), (3, 3), ("3", None)],
)
@pytest.mark.asyncio
async def test_runtime_serves_serial_reconnect_count(
    total: Any, expected: int | None
) -> None:
    srv = WebServer(
        _serial_shaped_radio(serial_reconnects_total=total),
        WebConfig(host="127.0.0.1", port=0),
    )
    assert (await _runtime_process(srv))["reconnectsTotal"] == expected


@pytest.mark.asyncio
async def test_runtime_serves_yaesu_reconnect_count() -> None:
    radio = _serial_shaped_radio(serial_reconnects_total=2)
    radio.backend_id = "yaesu_cat"
    radio.model = "FTX-1"
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    assert (await _runtime_process(srv))["reconnectsTotal"] == 2


@pytest.mark.asyncio
async def test_runtime_prefers_the_lan_count_when_a_watchdog_started() -> None:
    watchdog_task = asyncio.create_task(asyncio.sleep(0))
    await watchdog_task
    radio = _serial_shaped_radio(
        serial_reconnects_total=7, _watchdog_task=watchdog_task
    )
    srv = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    assert (await _runtime_process(srv))["reconnectsTotal"] == 0
