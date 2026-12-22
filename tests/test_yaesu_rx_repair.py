"""MOR-6056: YaesuCatRadio's RxRepairRadio facts and actions.

Pins the choices the session-owned repair loop relies on for the FTX-1:
the transmitting fact reads the reported PTT and the managed transmit
intent — never the USB audio driver's TX leg (the WSJT-X bridge holds
its lease while the radio receives) and never a frame counter the repair
could delay; the generation fact is ``_identity_generation`` twice
because every connect and every disconnect advances it; the TX admission
is a no-wait context because no second taker exists on this backend — a
TX push never queues behind a repair round.
"""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from rigplane.audio.session import AudioSession
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind


class _FakeAudioDriver:
    """In-memory stand-in for UsbAudioDriver (RX/TX leg liveness only)."""

    def __init__(self) -> None:
        self._rx_task: asyncio.Task[None] | None = None
        self._tx_task: asyncio.Task[None] | None = None

    @property
    def rx_running(self) -> bool:
        return self._rx_task is not None

    @property
    def tx_running(self) -> bool:
        return self._tx_task is not None

    def warm_usb_tree(self) -> None:
        """Product code calls the typed method; the double carries it."""


def _cat_reply(command: str) -> str:
    return {
        "ID;": "ID0840",
        "IF;": "IF00000014228000+000000200003",
    }[command]


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch) -> YaesuCatRadio:
    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.YaesuCatTransport.connect",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.YaesuCatTransport.close",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.YaesuCatTransport.io_available",
        True,
    )
    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.YaesuCatTransport.query",
        AsyncMock(side_effect=_cat_reply),
    )
    return YaesuCatRadio(
        device="/dev/fake0",
        audio_driver=_FakeAudioDriver(),  # type: ignore[arg-type]
    )


def _composition(kind: ManagedTxIntentKind) -> SimpleNamespace:
    """A managed-TX composition stub shaped like authority.snapshot_nowait."""
    return SimpleNamespace(
        authority=SimpleNamespace(
            snapshot_nowait=lambda: SimpleNamespace(
                state=SimpleNamespace(intent=SimpleNamespace(kind=kind))
            )
        )
    )


def test_link_up_follows_connected(radio: YaesuCatRadio) -> None:
    assert radio.connected is True
    assert radio.rx_repair_link_up() is True


def test_link_down_when_the_port_is_gone(
    radio: YaesuCatRadio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.YaesuCatTransport.io_available",
        False,
    )
    assert radio.connected is False
    assert radio.rx_repair_link_up() is False


def test_generation_is_the_identity_generation_twice(
    radio: YaesuCatRadio,
) -> None:
    generation = radio.rx_repair_connection_generation()
    assert generation == (radio._identity_generation, radio._identity_generation)


def test_not_transmitting_when_idle(radio: YaesuCatRadio) -> None:
    assert radio.rx_repair_transmitting() is False


def test_transmitting_when_ptt_reported(radio: YaesuCatRadio) -> None:
    radio._state.ptt = True
    assert radio.rx_repair_transmitting() is True


def test_transmitting_when_managed_tx_intent_live(radio: YaesuCatRadio) -> None:
    radio._managed_tx_composition = _composition(ManagedTxIntentKind.PTT)  # type: ignore[assignment]
    assert radio.rx_repair_transmitting() is True


def test_not_transmitting_when_managed_tx_intent_is_rx(
    radio: YaesuCatRadio,
) -> None:
    radio._managed_tx_composition = _composition(ManagedTxIntentKind.RX)  # type: ignore[assignment]
    assert radio.rx_repair_transmitting() is False


async def test_not_transmitting_when_only_the_tx_leg_is_live(
    radio: YaesuCatRadio,
) -> None:
    """An open transmit audio leg is NOT a transmission (MOR-6056).

    On macOS receive and transmit share one duplex stream, and the WSJT-X
    bridge holds its transmit lease the whole time it runs. Read as
    "transmitting", that leg parked the silence repair for ever after a
    power cycle and Retry refused with it. Reported PTT and the managed
    intent say when the radio transmits — nothing else.
    """
    driver = radio._audio_driver
    # A TX leg that never ends on its own: an event that is never set, not a
    # long sleep — the realtime guard would stop the session over a 3600 s
    # sleep.
    never = asyncio.Event()
    driver._tx_task = asyncio.ensure_future(never.wait())
    try:
        assert driver.tx_running
        assert radio.rx_repair_transmitting() is False
        # The transmission is what the driver cannot see: reported PTT and
        # the managed intent still count, leg or no leg.
        radio._state.ptt = True
        assert radio.rx_repair_transmitting() is True
        radio._state.ptt = False
        radio._managed_tx_composition = _composition(ManagedTxIntentKind.PTT)  # type: ignore[assignment]
        assert radio.rx_repair_transmitting() is True
    finally:
        driver._tx_task.cancel()
        try:
            await driver._tx_task
        except asyncio.CancelledError:
            pass


async def test_tx_admission_never_waits(radio: YaesuCatRadio) -> None:
    admission = radio.rx_repair_tx_admission()
    assert isinstance(admission, contextlib.AbstractAsyncContextManager)
    # No lock exists on this backend: two nested admissions both complete.
    async with admission:
        async with radio.rx_repair_tx_admission():
            pass
    assert not hasattr(radio, "_audio_tx_admission_lock")


async def test_transport_teardown_and_rebuild_are_noops(
    radio: YaesuCatRadio,
) -> None:
    # A serial USB radio has no network audio transport: both actions must
    # complete without touching the audio driver.
    driver = radio._audio_driver
    await radio.rx_repair_teardown_transport()
    await radio.rx_repair_rebuild_transport()
    assert not driver.rx_running
    assert not driver.tx_running


def test_session_gets_a_repair_loop(radio: YaesuCatRadio) -> None:
    session = radio.audio_session
    assert isinstance(session, AudioSession)
    assert session._rx_repair is not None


async def test_retry_audio_refuses_without_rx_demand(radio: YaesuCatRadio) -> None:
    # Same contract as CoreRadio.retry_audio: no RX demand, no repair.
    assert await radio.retry_audio() is False
    assert radio.audio_session._rx_repair._audio_silence_repair_task is None
