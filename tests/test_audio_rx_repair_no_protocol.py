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

    @property
    def rx_repair_link_up(self) -> bool:
        return True

    @property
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


def test_radio_without_repair_protocol_gets_no_repair_task() -> None:
    session = AudioSession(_BareRadio())
    assert session._rx_repair is None


def test_radio_with_repair_protocol_gets_an_idle_repair_loop() -> None:
    session = AudioSession(_RepairRadio())
    assert session._rx_repair is not None
    assert session._rx_repair._audio_silence_repair_task is None
