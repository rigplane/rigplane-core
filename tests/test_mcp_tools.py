"""Capability-derived tool table for the MCP extra (hardware-free)."""

from __future__ import annotations

import json
from pathlib import Path

from rigplane.capabilities import KNOWN_CAPABILITIES
from rigplane.mcp.command_capabilities import COMMAND_CAPABILITIES
from rigplane.mcp.server import META_TOOLS
from rigplane.mcp.tools import (
    derive_tools,
    input_schema,
    is_offerable,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = REPO_ROOT / "contracts" / "command-vocabulary.json"


def _fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Static table consistency -- the gate map must not invent commands or caps.
# ---------------------------------------------------------------------------


def test_command_capabilities_keys_are_published_commands() -> None:
    vocabulary = _fixture()
    unknown = set(COMMAND_CAPABILITIES) - set(vocabulary["commands"])
    assert not unknown, f"COMMAND_CAPABILITIES names not in vocabulary: {unknown}"


def test_command_capabilities_values_are_known_capabilities() -> None:
    unknown = {cap for caps in COMMAND_CAPABILITIES.values() for cap in caps}
    unknown -= KNOWN_CAPABILITIES
    assert not unknown, (
        f"COMMAND_CAPABILITIES names not in KNOWN_CAPABILITIES: {unknown}"
    )


def test_meta_tool_names_do_not_collide_with_commands() -> None:
    vocabulary = _fixture()
    meta = {tool["name"] for tool in META_TOOLS}
    assert not meta & set(vocabulary["commands"])


# ---------------------------------------------------------------------------
# Derivation rules.
# ---------------------------------------------------------------------------

_FAKE_VOCAB = {
    "commands": {"a": None, "b": None, "c": None, "d": None, "e": None},
    "metadata": {
        "a": {"effect_class": "read", "params": [], "state_field": None},
        "b": {"effect_class": "forbidden", "params": None, "state_field": None},
        "c": {
            "effect_class": "radio_write",
            "params": [
                {"name": "x", "kind": "integer", "required": True},
                {
                    "name": "mode",
                    "kind": "string",
                    "required": False,
                    "forbidden_values": ["AM"],
                },
            ],
            "state_field": "mode",
        },
        "d": {"effect_class": "switch", "params": [], "state_field": None},
        "e": {"effect_class": "switch", "params": [], "state_field": None},
    },
}


def _patch_gates(monkeypatch, gates: dict) -> None:
    monkeypatch.setattr("rigplane.mcp.tools.COMMAND_CAPABILITIES", gates)


def test_forbidden_and_unclassified_never_offered() -> None:
    tools = derive_tools(_FAKE_VOCAB, set())
    names = {tool["name"] for tool in tools}
    assert "b" not in names
    assert {"a", "c", "d", "e"} <= names


def test_capability_gate_filters_by_live_capabilities(monkeypatch) -> None:
    _patch_gates(monkeypatch, {"e": ("tsql",)})
    without = {t["name"] for t in derive_tools(_FAKE_VOCAB, set())}
    with_cap = {t["name"] for t in derive_tools(_FAKE_VOCAB, {"tsql"})}
    assert "e" not in without
    assert "e" in with_cap
    # The table differs per capability set: it is derived, not fixed.
    assert without != with_cap


def test_ungated_commands_are_always_offered(monkeypatch) -> None:
    _patch_gates(monkeypatch, {})
    assert {t["name"] for t in derive_tools(_FAKE_VOCAB, set())} >= {"a", "c", "d"}


def test_effect_class_maps_to_annotations() -> None:
    tools = {t["name"]: t for t in derive_tools(_FAKE_VOCAB, set())}
    assert tools["a"]["annotations"]["readOnlyHint"] is True
    assert tools["a"]["annotations"]["destructiveHint"] is False
    assert tools["c"]["annotations"]["readOnlyHint"] is False
    assert tools["c"]["annotations"]["destructiveHint"] is True


def test_input_schema_from_params() -> None:
    schema = input_schema("c", _FAKE_VOCAB["metadata"]["c"])
    assert schema["required"] == ["x"]
    assert schema["properties"]["x"] == {"type": "integer"}
    assert schema["properties"]["mode"]["not"] == {"enum": ["AM"]}
    assert schema["additionalProperties"] is False


def test_kinds_map_to_json_schema_types() -> None:
    for kind, expected in [
        ("boolean", {"type": "boolean"}),
        ("integer", {"type": "integer"}),
        ("number", {"type": "number"}),
        ("normalized", {"type": "number", "minimum": 0.0, "maximum": 1.0}),
    ]:
        meta = {"params": [{"name": "p", "kind": kind, "required": True}]}
        schema = input_schema("k", meta)
        assert schema["properties"]["p"] == expected, kind


def test_unknown_kind_stays_open_not_vetoed() -> None:
    meta = {"params": [{"name": "p", "kind": "brand-new-kind", "required": True}]}
    schema = input_schema("k", meta)
    assert schema["properties"]["p"] == {}


def test_real_vocabulary_produces_a_nonempty_derived_table() -> None:
    vocabulary = _fixture()
    # A generous capability set: every published capability.
    everything = set(KNOWN_CAPABILITIES)
    tools = derive_tools(vocabulary, everything)
    assert len(tools) >= 32  # the IC-705-class surface the ruling referenced
    forbidden = {
        name
        for name, meta in vocabulary["metadata"].items()
        if meta and meta.get("effect_class") == "forbidden"
    }
    assert forbidden and not ({t["name"] for t in tools} & forbidden)


def test_is_offerable_none_metadata_is_forbidden() -> None:
    assert not is_offerable("z", None, {"everything"})
