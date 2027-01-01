"""MOR-7061: ``GET /api/v1/capabilities`` marks a receive-only radio.

A radio whose profile carries a ``[receive_only]`` table refuses every
write, so the page offers no band/mode/filter choice and sends no tuning
command for it. The payload carries ``receiveOnly: true`` only then; every
other radio's payload has no such key at all. The example profile is built
by the shared helper from a loaded shipped profile plus an injected
``[receive_only]`` spec, so the mechanism keeps its coverage after the
IC-7110 turned full-control (MOR-7138).
"""

from __future__ import annotations

import pytest

from rigplane.core.radio_protocol import ReceiveOnlyCapable
from rigplane.radio_protocol import AudioCapable, DualReceiverCapable, ScopeCapable
from rigplane.runtime.tx_interlock import receive_only_refusal
from rigplane.web.api_contract import RESPONSE_FIELD_CONTRACTS
from rigplane.web.server import WebServer

from test_receive_only_profile import _load_receive_only_profile
from test_web_capability_guards import _FakeWriter, _make_radio, _parse_json_body


class _ReceiveOnlyFakeRadio(
    ScopeCapable, AudioCapable, DualReceiverCapable, ReceiveOnlyCapable
):
    """Fake radio reporting the profile's own receive-only fact (MOR-7061).

    Mirrors ``IcomRadio.is_receive_only``: the fact comes from the resolved
    profile (``receive_only_bodies is not None``), never from a second flag.
    """

    @property
    def is_receive_only(self) -> bool:
        return self.profile.receive_only_bodies is not None

    def refuse_tx_if_receive_only(self, operation: str) -> None:
        if self.profile.receive_only_bodies is not None:
            raise receive_only_refusal(operation)


def _receive_only_radio(tmp_path, model: str = "IC-7300"):
    """The shipped profile with an injected ``[receive_only]`` table."""
    profile = _load_receive_only_profile(tmp_path, model)
    radio = _ReceiveOnlyFakeRadio()
    radio.model = model
    radio.connected = True
    radio.control_connected = False
    radio.radio_ready = True
    radio.capabilities = set(profile.capabilities)
    radio.profile = profile
    return radio


async def _capabilities(radio) -> dict:
    srv = WebServer(radio)
    writer = _FakeWriter()
    await srv._serve_capabilities(writer)  # noqa: SLF001
    return _parse_json_body(writer)


def test_contract_lists_receive_only_as_optional() -> None:
    optional = RESPONSE_FIELD_CONTRACTS["/api/v1/capabilities"].get("optional", ())
    assert "receiveOnly" in optional


@pytest.mark.asyncio
async def test_receive_only_radio_payload_carries_the_key(tmp_path) -> None:
    data = await _capabilities(_receive_only_radio(tmp_path, "IC-7300"))
    assert data["receiveOnly"] is True
    # The catalogs the page still reads stay published.
    assert len(data["modes"]) > 0
    assert len(data["filters"]) > 0
    assert len(data["freqRanges"]) > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["IC-7300", "IC-7610", "IC-9700", "IC-705", "FTX-1", "G7250", "IC-7110"],
)
async def test_ordinary_radio_payload_has_no_key(model: str) -> None:
    """Full-control profiles carry no ``receiveOnly`` key (MOR-7138: the
    IC-7110's ``[receive_only]`` table is gone)."""
    data = await _capabilities(_make_radio(model))
    assert "receiveOnly" not in data
