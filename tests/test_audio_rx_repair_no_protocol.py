"""MOR-6056: the session-owned RX repair loop follows the RxRepairRadio
protocol — a radio without it gets no repair (and no repair task)."""

import asyncio

from rigplane.audio.session import AudioSession


class _BareRadio:
    """AudioTransport-shaped stand-in without the RxRepairRadio members."""

    audio_setup_order = "rx_first"


class _RepairRadio:
    """Minimal RxRepairRadio implementation (positive control)."""

    audio_setup_order = "rx_first"

    def rx_repair_link_up(self) -> bool:
        return True

    def rx_repair_connection_generation(self) -> tuple[int, int]:
        return (0, 0)

    def rx_repair_transmitting(self) -> bool:
        return False

    async def rx_repair_teardown_transport(self) -> None:
        pass

    async def rx_repair_rebuild_transport(self) -> None:
        pass

    def rx_repair_tx_admission(self) -> asyncio.Lock:
        return asyncio.Lock()

    def rx_repair_report_failed(self) -> None:
        pass

    async def rx_repair_wait_device_list(self) -> None:
        pass


def test_radio_without_repair_protocol_gets_no_repair_task() -> None:
    session = AudioSession(_BareRadio())
    assert session._rx_repair is None


def test_radio_with_repair_protocol_gets_an_idle_repair_loop() -> None:
    session = AudioSession(_RepairRadio())
    assert session._rx_repair is not None
    assert session._rx_repair._audio_silence_repair_task is None


class _LateFieldsRadio:
    """RxRepairRadio whose connection facts exist only after connect().

    The generation and link facts read instance fields that the radio
    assigns when the connection lands — a session created before that
    moment must still get a repair loop, which holds only while the
    protocol members are plain methods (never evaluated by isinstance).
    """

    audio_setup_order = "rx_first"

    def rx_repair_link_up(self) -> bool:
        return self._link_up

    def rx_repair_connection_generation(self) -> tuple[int, int]:
        return self._generation

    def rx_repair_transmitting(self) -> bool:
        return False

    async def rx_repair_teardown_transport(self) -> None:
        pass

    async def rx_repair_rebuild_transport(self) -> None:
        pass

    def rx_repair_tx_admission(self) -> asyncio.Lock:
        return asyncio.Lock()

    def rx_repair_report_failed(self) -> None:
        pass

    async def rx_repair_wait_device_list(self) -> None:
        pass


async def test_session_created_before_connection_fields_still_repairs() -> None:
    """A session made before the connection fields exist must still repair.

    On Python 3.11 ``isinstance(radio, RxRepairRadio)`` evaluates the
    protocol's *property* getters: while ``_generation``/``_link_up`` are
    not set yet the getter raises, ``hasattr`` answers False, and the
    session is born with ``_rx_repair is None`` — audio later going silent
    gets no repair, ever, because the isinstance decision is taken once at
    construction. (Python 3.13 checks the attribute differently and this
    test may pass there even before the fix; the fix — making the facts
    methods, never evaluated by isinstance — is what pins the behaviour.)
    """
    radio = _LateFieldsRadio()
    session = AudioSession(radio)
    # The connection lands after the session exists.
    radio._link_up = True
    radio._generation = (7, 0)
    repair = session._rx_repair
    assert repair is not None
    # RX demand is held and audio goes silent: a repair must be scheduled.
    session._rx_subs.append(object())  # type: ignore[arg-type]
    repair.handle_session_event("rx_silent")
    try:
        assert repair._audio_silence_repair_task is not None
    finally:
        await repair.cancel()
