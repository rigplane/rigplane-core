"""MOR-5860: the capabilities body publishes the profile's ``[memory]`` section.

In memory mode the tuning arrows step the memory channel instead of the
frequency, so the frontend needs the channel bounds and the ``recall``
fact. They live in the profile (``[memory]`` in ``rigs/*.toml``) and reach
the client as ``memory`` on ``/api/v1/capabilities`` and inside
``capabilities`` on ``/api/v1/info`` — never a client-side constant. The
expectations below are literals read from the shipped profiles: two
single-list radios with different ranges (FTX-1 1-99, IC-7610 1-101),
grouped radios whose first channel is 0 (IC-705, IC-7110 0-99/0-99 with
recall), a radio that cannot recall (IC-9700) and a radio without the
section (TX-500).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.profiles import RadioProfile
from rigplane.profiles.rig_loader import RigConfig, discover_rigs
from rigplane.runtime.radio import IcomRadio
from rigplane.web.api_contract import RESPONSE_FIELD_CONTRACTS, MemoryCapability
from rigplane.web.server import WebConfig, WebServer

ROOT = Path(__file__).resolve().parents[1]
_GOLDEN = ROOT / "frontend/src/lib/transport/__tests__/fixtures/state-wire-goldens.json"
_RIGS = discover_rigs(ROOT / "rigs")

FTX1_MEMORY: MemoryCapability = {
    "addressing": "channel",
    "firstGroup": 0,
    "lastGroup": 0,
    "firstChannel": 1,
    "lastChannel": 99,
    "recall": True,
}

# Each shipped profile with a ``[memory]`` section with the section as
# served, and one without the section.
_SERVED: dict[str, MemoryCapability | None] = {
    "FTX-1": FTX1_MEMORY,
    "IC-7300": FTX1_MEMORY,
    "IC-7300MK2": FTX1_MEMORY,
    "IC-7610": {**FTX1_MEMORY, "lastChannel": 101},
    "IC-705": {
        "addressing": "group_channel",
        "firstGroup": 0,
        "lastGroup": 99,
        "firstChannel": 0,
        "lastChannel": 99,
        "recall": True,
    },
    "IC-9700": {
        "addressing": "band_channel",
        "firstGroup": 1,
        "lastGroup": 3,
        "firstChannel": 1,
        "lastChannel": 99,
        "recall": False,
    },
    "IC-7110": {
        "addressing": "group_channel",
        "firstGroup": 0,
        "lastGroup": 99,
        "firstChannel": 0,
        "lastChannel": 99,
        "recall": True,
    },
    "TX-500": None,
}


class _Writer:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None


def _production_radio(rig: RigConfig) -> object:
    """The backend production builds for *rig*, never connected.

    Same construction as ``tests/test_cw_text_capability.py``: nothing is
    opened (``/dev/null`` and TEST-NET are never dialled).
    """
    if rig.protocol_type == "yaesu_cat":
        return YaesuCatRadio("/dev/null", profile=rig)
    profile: RadioProfile = rig.to_profile()
    if rig.protocol_type == "civ":
        return IcomRadio("192.0.2.1", profile=profile)
    raise AssertionError(f"{rig.model}: served by its configured profile, not a radio")


def _server_for(model: str) -> WebServer:
    """The server production runs for *model*: its backend where one exists.

    A model whose backend this suite never builds (the TX-500) is served
    through the configured-profile path the server supports without a radio,
    not through an attribute-only fake that merely happens to satisfy the
    handlers.
    """
    rig = _RIGS[model]
    if rig.protocol_type in ("yaesu_cat", "civ"):
        return WebServer(_production_radio(rig), WebConfig(host="127.0.0.1", port=0))
    return WebServer(None, WebConfig(host="127.0.0.1", port=0, radio_model=model))


async def _get(server: WebServer, path: str) -> dict:
    writer = _Writer()
    await server._handle_http(writer, "GET", path, headers={})  # noqa: SLF001
    text = writer.buffer.decode("ascii", errors="replace")
    assert int(text.split(" ", 2)[1]) == 200, text[:200]
    return cast(dict, json.loads(text[text.index("\r\n\r\n") + 4 :]))


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "expected"), sorted(_SERVED.items()))
async def test_capability_endpoints_publish_the_profile_memory_section(
    model: str, expected: MemoryCapability | None
) -> None:
    server = _server_for(model)
    served = await _get(server, "/api/v1/capabilities")
    info_caps = (await _get(server, "/api/v1/info"))["capabilities"]
    for caps in (served, info_caps):
        if expected is None:
            assert "memory" not in caps
        else:
            assert caps["memory"] == expected


@pytest.mark.asyncio
async def test_a_configured_model_without_a_radio_publishes_its_section() -> None:
    """No radio attached yet: the configured model's profile answers."""
    server = WebServer(None, WebConfig(host="127.0.0.1", port=0, radio_model="FTX-1"))
    served = await _get(server, "/api/v1/capabilities")
    info_caps = (await _get(server, "/api/v1/info"))["capabilities"]
    assert served["memory"] == FTX1_MEMORY
    assert info_caps["memory"] == FTX1_MEMORY


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["FTX-1", "IC-7610", "IC-705"])
async def test_state_wire_goldens_carry_the_served_memory_section(model: str) -> None:
    """The frontend reads the bounds and the ``recall`` fact from the goldens.

    ``frontend/src/lib/runtime/commands/__tests__/mor5860-memory-step
    .isolated.test.ts`` steps channels over the FTX-1's and the IC-7610's
    capabilities, and ``semantic-memory-wiring.component.test.ts`` gates its
    Recall clicks (MOR-5724) on the ``recall`` of these three, so their
    committed ``memory`` must be what the handler serves.
    """
    server = WebServer(
        _production_radio(_RIGS[model]),
        WebConfig(host="127.0.0.1", port=0),
    )
    served = cast(
        MemoryCapability, (await _get(server, "/api/v1/capabilities"))["memory"]
    )
    golden = json.loads(_GOLDEN.read_text(encoding="utf-8"))[model]["capabilities"]
    assert golden["memory"] == served


def test_capabilities_contract_lists_memory_as_optional() -> None:
    optional = RESPONSE_FIELD_CONTRACTS["/api/v1/capabilities"].get("optional", ())
    assert "memory" in optional


def test_every_shipped_profile_with_a_memory_section_is_listed() -> None:
    """A new profile with ``[memory]`` must get its served section reviewed."""
    with_section = {
        model for model, rig in _RIGS.items() if rig.to_profile().memory is not None
    }
    assert with_section == {
        model for model, served in _SERVED.items() if served is not None
    }
