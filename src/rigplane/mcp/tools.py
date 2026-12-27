"""Derive an MCP tool table from the rigplane command vocabulary.

The tool table is never hardcoded per radio: it is the intersection of

* the published command vocabulary (``GET /api/v1/commands/vocabulary`` --
  the machine-readable client contract of MOR-5020, served at runtime by the
  web tier and identical to ``contracts/command-vocabulary.json``), and
* the live capability set (``GET /api/v1/capabilities`` -- the radio's own
  statement of what it supports).

Rules (mirroring how the web UI enables controls):

* a command whose ``effect_class`` is ``forbidden`` -- including every
  unclassified name -- is never offered;
* a command with a known capability gate is offered only when the radio
  reports every capability it requires (``command_capabilities.py``);
* every parameter carries the vocabulary's declared kind; ``forbidden_values``
  / ``safe_values`` tighten the schema where the table declares them;
* MCP tool annotations come from the effect class so clients can tell a read
  from a state-changing write before invoking anything.
"""

from __future__ import annotations

from typing import Any

from ..core.command_dispatch import command_descriptor
from .command_capabilities import COMMAND_CAPABILITIES

#: Vocabulary parameter kinds -> JSON Schema fragments. ``normalized`` and
#: ``normalized-unit`` are fractions of the radio's native range (MOR-1579:
#: the web tier scales them to wire units); they stay open above 1.0 because
#: ``normalized-unit`` may carry a unit string, and unit spellings are not
#: vocabulary-enumerated.
_KIND_SCHEMAS: dict[str, dict[str, Any]] = {
    "boolean": {"type": "boolean"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "normalized": {"type": "number", "minimum": 0.0, "maximum": 1.0},
    "normalized-unit": {"type": ["number", "string"]},
    "receiver": {"type": "integer", "enum": [0, 1]},
    "string": {"type": "string"},
    "vfo": {"type": "string"},
    "vfo-slot": {"type": "string"},
    "tuning-source": {"type": "string"},
}

_EFFECT_LABELS = {
    "read": "Read-only: reports radio state without changing it.",
    "switch": "Changes an operating control.",
    "power": "Changes transmitter power state.",
    "radio_write": "Writes to the radio (non-transmitting).",
}


def param_schema(param: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """JSON Schema fragment for one vocabulary parameter."""
    kind = param["kind"]
    if kind not in _KIND_SCHEMAS:
        # Unknown kinds get an open schema instead of a refusal: the server
        # validates and is the authority; a stale client module must not
        # veto newer vocabulary.
        schema: dict[str, Any] = {}
    else:
        schema = dict(_KIND_SCHEMAS[kind])
    if param.get("forbidden_values"):
        schema["not"] = {"enum": list(param["forbidden_values"])}
    if param.get("safe_values"):
        allowed = set(schema.get("enum", [])) | set(param["safe_values"])
        schema["enum"] = sorted(allowed, key=str)
    return param["name"], schema


def input_schema(command: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Build the MCP ``inputSchema`` for one vocabulary command."""
    params = metadata.get("params") or []
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in params:
        name, schema = param_schema(param)
        properties[name] = schema
        if param.get("required"):
            required.append(name)
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def tool_annotations(metadata: dict[str, Any]) -> dict[str, bool]:
    """MCP tool annotations from the vocabulary effect class."""
    effect = metadata.get("effect_class")
    return {
        "readOnlyHint": effect == "read",
        "destructiveHint": effect in ("power", "radio_write"),
        "idempotentHint": effect == "read",
    }


def required_capabilities(command: str) -> tuple[str, ...]:
    """Every capability one command needs, from both declared sources.

    A command is gated inline at its web dispatch site
    (``ControlHandler._ensure_capability``, mirrored in
    ``command_capabilities.COMMAND_CAPABILITIES``) and/or by its
    descriptor's ``required_capability`` (core.command_dispatch). The
    stricter union applies; unknown commands keep only the static map.
    """
    required = set(COMMAND_CAPABILITIES.get(command, ()))
    descriptor = command_descriptor(command)
    if descriptor is not None and descriptor.required_capability:
        required.add(descriptor.required_capability)
    return tuple(sorted(required))


def tool_description(command: str, metadata: dict[str, Any]) -> str:
    effect = metadata.get("effect_class")
    label = _EFFECT_LABELS.get(effect or "", "Command.")
    gates = required_capabilities(command)
    gate_note = f" Requires radio capabilities: {', '.join(gates)}." if gates else ""
    state_field = metadata.get("state_field")
    state_note = (
        f" Changes the ``{state_field}`` field of ``get_state``." if state_field else ""
    )
    return f"rigplane command ``{command}`` via the web command path. {label}{gate_note}{state_note}"


def is_offerable(
    command: str,
    metadata: dict[str, Any],
    capabilities: set[str],
) -> bool:
    """Whether one vocabulary command becomes a tool for this radio."""
    if metadata is None or metadata.get("effect_class") in (None, "forbidden"):
        # Unclassified commands are forbidden (command_metadata.py) and
        # forbidden commands must not reach an agent-facing surface.
        return False
    required = required_capabilities(command)
    return all(cap in capabilities for cap in required)


def derive_tools(
    vocabulary: dict[str, Any],
    capabilities: set[str],
) -> list[dict[str, Any]]:
    """The MCP tool table (name/description/inputSchema/annotations dicts).

    ``vocabulary`` is the parsed ``GET /api/v1/commands/vocabulary`` body
    (same shape as ``contracts/command-vocabulary.json``); ``capabilities``
    is the radio's live capability list.
    """
    metadata_map: dict[str, Any] = vocabulary.get("metadata", {})
    tools: list[dict[str, Any]] = []
    for command, metadata in sorted(metadata_map.items()):
        if not is_offerable(command, metadata or {}, capabilities):
            continue
        tools.append(
            {
                "name": command,
                "description": tool_description(command, metadata),
                "inputSchema": input_schema(command, metadata),
                "annotations": tool_annotations(metadata),
            }
        )
    return tools
