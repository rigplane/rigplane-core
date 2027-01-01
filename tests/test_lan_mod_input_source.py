"""The MOD input that carries network sound is the profile's own number."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from test_mor4437_transport_capabilities import (
    TestCapabilitiesEndpointTransportGate as _CapabilitiesEndpoint,
)

from rigplane.audio.route import resolve_audio_route, rigctld_wsjtx_policy
from rigplane.backends.ic705.serial import XieguSerialRadio
from rigplane.backends.ic7300.serial import Ic7300SerialRadio
from rigplane.commands.bound import BoundCommands
from rigplane.profiles import get_radio_profile
from rigplane.radio import IcomRadio
from rigplane.web.handlers.audio import browser_tx_audio_facts
from rigplane.web.radio_poller import RadioPoller
from rigplane.web.server import WebServer


def _lan(model: str) -> IcomRadio:
    return IcomRadio("192.0.2.1", model=model)


@pytest.mark.parametrize(
    "model,required,wsjtx",
    [
        ("IC-7610", 5, (2, 5)),
        ("IC-9700", 5, (1, 5)),
        ("IC-7300MK2", 5, (1, 5)),
        ("G7250", 3, (None, None)),
        # Declares the input but not the routing the window acts on.
        ("IC-905", None, (None, None)),
        ("IC-705", None, (None, None)),
        ("X6200", None, (None, None)),
    ],
)
def test_lan_source_follows_the_profile(
    model: str, required: int | None, wsjtx: tuple[int | None, int | None]
) -> None:
    radio = _lan(model)
    assert browser_tx_audio_facts(radio).required_mod_input_source == required
    assert rigctld_wsjtx_policy(resolve_audio_route(radio)) == wsjtx


def test_usb_links_require_no_network_input() -> None:
    for radio in (
        XieguSerialRadio(device="/dev/null", model="G7250"),
        Ic7300SerialRadio(device="/dev/null", model="IC-7300MK2"),
    ):
        assert browser_tx_audio_facts(radio).required_mod_input_source is None


@pytest.mark.parametrize(
    "model,setter,wire",
    [
        ("G7250", "set_data_off_mod_input", "fefea0e01a05006603fd"),
        ("IC-7610", "set_data_off_mod_input", "fefe98e01a05009105fd"),
        ("IC-9700", "set_data_off_mod_input", "fefea2e01a05011505fd"),
        # The write of rigctld's WSJT-X mode and of TCI's digital modes.
        ("IC-9700", "set_data1_mod_input", "fefea2e01a05011605fd"),
        ("IC-7300MK2", "set_data_off_mod_input", "fefeb6e01a05008405fd"),
    ],
)
def test_switching_to_the_network_input_sends_the_radios_own_bytes(
    model: str, setter: str, wire: str
) -> None:
    radio = _lan(model)
    source = browser_tx_audio_facts(radio).required_mod_input_source
    assert source is not None
    build = getattr(BoundCommands(radio.profile.command_map), setter)
    frame = build(source, to_addr=radio.profile.civ_addr)
    assert frame.hex() == wire


def test_g7250_names_one_setting_for_data_on_and_off() -> None:
    commands = get_radio_profile("G7250").command_map
    for verb in ("get", "set"):
        assert commands.get(f"{verb}_data1_mod_input") == commands.get(
            f"{verb}_data_off_mod_input"
        )


@pytest.mark.asyncio
async def test_the_inputs_are_offered_only_on_a_link_that_answers_them() -> None:
    served = _CapabilitiesEndpoint._served_capabilities  # noqa: SLF001
    both = [{"value": 0, "label": "MIC"}, {"value": 3, "label": "LAN"}]
    lan = await served(_lan("G7250"))
    assert (lan["dataModeInputs"], lan["audioTxRequiredModInputSource"]) == (both, 3)
    usb = await served(XieguSerialRadio(device="/dev/null", model="G7250"))
    assert (usb["dataModeInputs"], usb["audioTxRequiredModInputSource"]) == ([], None)
    # Declares inputs but no routing gap: unchanged on USB.
    ic7300mk2 = await served(Ic7300SerialRadio(device="/dev/null", model="IC-7300MK2"))
    assert ic7300mk2["dataModeInputs"]


@pytest.mark.asyncio
async def test_the_page_learns_which_link_needs_data_for_its_sound() -> None:
    """MOR-4822: said for the G7250 over USB only, absent everywhere else."""
    served = _CapabilitiesEndpoint._served_capabilities  # noqa: SLF001
    usb = await served(XieguSerialRadio(device="/dev/null", model="G7250"))
    assert usb["computerVoiceNeedsData"] is True
    for radio in (
        _lan("G7250"),
        Ic7300SerialRadio(device="/dev/null", model="IC-7300MK2"),
    ):
        assert "computerVoiceNeedsData" not in await served(radio)


@pytest.mark.asyncio
@pytest.mark.parametrize("model,twin", [("G7250", 3), ("IC-7610", None)])
async def test_one_setting_answers_for_both_data_states(
    monkeypatch: pytest.MonkeyPatch, model: str, twin: int | None
) -> None:
    """The G7250 has one source for DATA off and on, the IC-7610 has two."""
    radio = _lan(model)
    monkeypatch.setattr(radio, "get_data1_mod_input", AsyncMock(return_value=3))
    server = WebServer(radio)
    poller = RadioPoller(
        radio, server.command_queue, state_store=server.command_state_store
    )
    await poller._read_mod_input("data1_mod_input")  # noqa: SLF001
    read = {
        field.path.name: field.value
        for field in server.command_state_store.snapshot().fields
    }
    assert read.get("data1_mod_input") == 3
    assert read.get("data_off_mod_input") == twin
