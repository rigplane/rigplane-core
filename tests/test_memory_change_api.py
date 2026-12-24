"""The ``memory_change`` wire contract (MOR-6206): strict request, full answer."""

from __future__ import annotations

from typing import Any

import pytest

from rigplane.core.memory_change import (
    MemoryChangeResult,
    MemoryClearSlot,
    MemoryCopyFrom,
    MemoryEdit,
    MemoryRestore,
)
from rigplane.core.types import MemoryEntry, RepeaterShiftDirection, ToneSquelchType
from rigplane.web.memory_api import MemoryChangeRequest, change_payload

_SLOT: dict[str, Any] = {"group": 1, "channel": 7, "expected": "empty"}


@pytest.mark.parametrize(
    ("params", "change"),
    [
        ({"action": "clear"}, MemoryClearSlot()),
        ({"action": "restore", "revision": "ab"}, MemoryRestore("ab")),
        (
            {
                "action": "copy",
                "source": {"group": 0, "channel": 3, "revision": "cd"},
            },
            MemoryCopyFrom(0, 3, "cd"),
        ),
        (
            {
                "action": "edit",
                "edit": {
                    "name": "",
                    "frequencyHz": 145_500_000,
                    "dataMode": False,
                    "duplex": "minus",
                    "toneMode": "tsql",
                    "tsqlCentiHz": 8850,
                },
            },
            MemoryEdit(
                name="",
                frequency_hz=145_500_000,
                data_mode=False,
                duplex=RepeaterShiftDirection.MINUS,
                tone_mode=ToneSquelchType.TSQL,
                tsql_centihz=8850,
            ),
        ),
    ],
)
def test_each_action_parses_to_its_type(params: dict[str, Any], change: object) -> None:
    request = MemoryChangeRequest.parse(_SLOT | params)
    assert request == MemoryChangeRequest(1, 7, "empty", change)  # type: ignore[arg-type]


def test_an_edit_carries_only_the_named_fields() -> None:
    request = MemoryChangeRequest.parse(
        _SLOT | {"action": "edit", "edit": {"name": "", "dataMode": False}}
    )
    assert isinstance(request.change, MemoryEdit)
    # An empty name and "off" are changes, not "leave it alone".
    assert request.change.requested() == {"name": "", "data_mode": False}


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"action": "erase"},
        {"action": "clear", "channel": True},
        {"action": "clear", "channel": 7.0},
        {"action": "clear", "group": None},
        {"action": "clear", "expected": None},
        {"action": "clear", "revision": "ab"},
        {"action": "restore"},
        {"action": "copy", "source": {"group": 0, "channel": 3}},
        {"action": "copy", "source": [0, 3, "cd"]},
        {"action": "edit"},
        {"action": "edit", "edit": {}},
        {"action": "edit", "edit": {"split": True}},
        {"action": "edit", "edit": {"frequencyHz": "145500000"}},
        {"action": "edit", "edit": {"filter": True}},
        {"action": "edit", "edit": {"duplex": "up"}},
        {"action": "edit", "edit": {"toneMode": "beep"}},
    ],
)
def test_a_malformed_request_is_refused(params: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        MemoryChangeRequest.parse(_SLOT | params)


def test_the_answer_always_has_every_key() -> None:
    assert change_payload(MemoryChangeResult("not_sent", "cannot_read")) == {
        "outcome": "not_sent",
        "reason": "cannot_read",
        "detail": None,
        "entry": None,
        "revision": None,
        "keptRevision": None,
    }
    entry = MemoryEntry(group=1, channel=7, empty=True)
    answer = change_payload(
        MemoryChangeResult("done", entry=entry, revision="empty", kept_revision="ab")
    )
    assert answer["entry"] is not None and answer["entry"]["status"] == "empty"
    assert answer["keptRevision"] == "ab"
