"""MOR-6363: what the page may rely on while it keeps its view of a lost radio.

A reconnect attempt publishes a new provider generation and nothing else a
user could see: the capabilities are the same document, the state still says
that the radio is away. The page test replays one attempt under new
generation numbers, and these rows are what makes that replay truthful.
"""

from __future__ import annotations

from typing import Any

import pytest
from outage_ws_trace import FAMILIES, capture_outage


def _without_generation(capabilities: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in capabilities.items() if k != "providerGeneration"}


@pytest.mark.parametrize("family", FAMILIES)
def test_an_attempt_changes_only_the_generation(family: str) -> None:
    outage = capture_outage(family)
    published = [*outage["away"], outage["back"]]
    generations = [item["envelope"]["providerGeneration"] for item in published]
    assert generations == sorted(set(generations))

    first = outage["away"][0]
    for item in published:
        assert item["envelope"]["type"] == "full"
        assert (
            item["capabilities"]["providerGeneration"]
            == item["envelope"]["providerGeneration"]
        )
        assert _without_generation(item["capabilities"]) == _without_generation(
            first["capabilities"]
        )
    for item in outage["away"]:
        state = item["envelope"]["data"]
        assert state["radioHealth"]["readiness"] != "ready"
        assert state["active"] == first["envelope"]["data"]["active"]

    back = outage["back"]["envelope"]["data"]
    assert back["connection"]["radioReady"] is True
    assert back["radioHealth"]["readiness"] == "ready"
    assert back["radioHealth"]["radioLink"] == "connected"
    assert back["radioHealth"]["likelyCause"] == "unknown"
