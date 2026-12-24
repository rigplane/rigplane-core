"""MOR-5899: SWR and power out of a Yaesu CAT radio while it transmits.

The whole product path on real CAT bytes: ``POST .../transmit_on`` keys the
radio through the managed-transmit composition, the poller sees PTT and reads
``RM5;`` (PO) and ``RM6;`` (SWR), and the public state carries both. In receive
the two are not in use: null and ``unavailable``, never a zero.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import ServerStatePublic
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane_testkit.fixture_rows import read_cat_rows
from rigplane_testkit.yaesu import FakeCatRadio
from rigplane_testkit.yaesu.replay import RecordedCatAnswerTable
from test_rigctld_client_managed_poller import _assert_accepted, _command, _shutdown
from test_yaesu_audio import FakeAudioDriver

_PAIRS = Path(__file__).parent / "fixtures" / "ftx1" / "cat_pairs.jsonl"
_SETTLE_S = 20.0

# (profile, digits after the main value in an RM answer): the FTX-1 answers
# MAIN and SUB groups, the FT-991A one group.
_RADIOS = [
    pytest.param("ftx1", "000", id="ftx1"),
    pytest.param("ft991a", "", id="ft991a"),
]


class _SilentAlcRadio(FakeCatRadio):
    """A radio that never answers the ALC read, neither data nor ``?;``."""

    def _reply_for(self, body: str) -> str | None:
        return None if body == "RM4" else super()._reply_for(body)


@asynccontextmanager
async def _serving(
    tmp_path: Path,
    profile: str,
    sub: str,
    wire_type: type[FakeCatRadio] = FakeCatRadio,
):
    recorded = (
        RecordedCatAnswerTable.from_cat_pairs(read_cat_rows(_PAIRS))
        if profile == "ftx1"
        else None
    )
    wire = wire_type(profile=profile, recorded_answers=recorded)
    for meter, main in (("3", "000"), ("4", "020"), ("5", "093"), ("6", "048")):
        wire.hold(f"RM{meter}", f"{main}{sub}")
    await wire.start()
    radio = YaesuCatRadio(
        wire.device_url, profile=profile, audio_driver=FakeAudioDriver()
    )
    composition = ManagedTxComposition(radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(radio, composition)
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    try:
        await radio.connect()
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        await server.start()
        await await_until(
            lambda: (
                composition.authority.snapshot_nowait().provider_generation is not None
                and _state(server).ptt is False
            ),
            timeout=_SETTLE_S,
            description="receiving with a transmit provider",
        )
        yield wire, server
    finally:
        await _shutdown(composition)
        await server.stop()
        await radio.disconnect()
        await wire.stop()


def _state(server: WebServer) -> ServerStatePublic:
    return ServerStatePublic.model_validate(server.build_public_state())


def _availability(state: ServerStatePublic, field: str) -> str:
    assert state.fieldStatus is not None
    return state.fieldStatus[field].availability


@pytest.mark.timeout(90)
@pytest.mark.parametrize(("profile", "sub"), _RADIOS)
async def test_power_and_swr_are_published_while_keyed_only(
    tmp_path: Path, profile: str, sub: str
) -> None:
    async with _serving(tmp_path, profile, sub) as (wire, server):
        receiving = _state(server)
        assert receiving.powerMeter is None
        assert receiving.swrMeter is None
        assert _availability(receiving, "powerMeter") == "unavailable"
        assert _availability(receiving, "swrMeter") == "unavailable"
        assert not {"RM5;", "RM6;"} & set(wire.commands)

        _assert_accepted(*await _command(server.port, "transmit_on"), "transmit_on")
        await await_until(
            lambda: _state(server).swrMeter is not None,
            timeout=_SETTLE_S,
            description="SWR published while keyed",
        )
        keyed = _state(server)
        assert keyed.ptt is True
        assert keyed.powerMeter == 93
        assert keyed.swrMeter == pytest.approx(1.5)
        assert _availability(keyed, "powerMeter") == "available"
        assert _availability(keyed, "swrMeter") == "available"
        # No watt table in the profile: the reading says it is a raw one.
        assert keyed.fieldStatus is not None
        assert "uncalibrated" in keyed.fieldStatus["powerMeter"].quality
        assert "calibrated" in keyed.fieldStatus["swrMeter"].quality

        _assert_accepted(*await _command(server.port, "force_off"), "force_off")
        await await_until(
            lambda: _state(server).swrMeter is None,
            timeout=_SETTLE_S,
            description="SWR gone after release",
        )
        assert _state(server).powerMeter is None
        assert wire.ptt is False


@pytest.mark.timeout(90)
@pytest.mark.parametrize(("profile", "sub"), _RADIOS)
async def test_an_unanswered_alc_read_does_not_hide_power_and_swr(
    tmp_path: Path, profile: str, sub: str
) -> None:
    async with _serving(tmp_path, profile, sub, _SilentAlcRadio) as (wire, server):
        _assert_accepted(*await _command(server.port, "transmit_on"), "transmit_on")
        await await_until(
            lambda: "RM4;" in wire.commands,
            timeout=_SETTLE_S,
            description="ALC asked while keyed",
        )
        await await_until(
            lambda: _state(server).swrMeter is not None,
            timeout=_SETTLE_S,
            description="SWR published although ALC stays silent",
        )
        keyed = _state(server)
        assert keyed.powerMeter == 93
        assert keyed.swrMeter == pytest.approx(1.5)
        assert keyed.alcMeter is None
