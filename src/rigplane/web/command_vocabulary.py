"""Runtime builder of the machine-readable command vocabulary (MOR-5020).

Single source for the vocabulary document:

* ``.github/scripts/gen-command-vocabulary.py`` imports
  :func:`build_command_vocabulary` to publish
  ``contracts/command-vocabulary.json``;
* ``GET /api/v1/commands/vocabulary`` serves it to clients at runtime --
  the same table the fixture carries, derived from the same
  ``ControlHandler._COMMANDS`` set, so a client (the MCP extra, a third
  party) never has to copy the command list into its own source.

Field semantics are those of ``command_metadata``'s module docstring and
the fixture's header: ``commands`` maps every published name to its
descriptor entry or ``null``, ``metadata`` maps it to machine-readable
client metadata.
"""

from __future__ import annotations

from typing import Any

from ..core.command_dispatch import command_descriptor
from .handlers.command_metadata import (  # noqa: TID251
    CommandParam,
    command_metadata,
)
from .handlers.control import ControlHandler  # noqa: TID251

_SOURCE = "rigplane.web.handlers.control.ControlHandler._COMMANDS"
_GENERATOR = ".github/scripts/gen-command-vocabulary.py"


def _descriptor_entry(name: str) -> dict[str, Any] | None:
    descriptor = command_descriptor(name)
    if descriptor is None:
        return None
    keys = (
        descriptor.argument_names
        if descriptor.result_names is None
        else descriptor.result_names
    )
    return {"descriptor": descriptor.name, "result_keys": list(keys)}


def _param_entry(param: CommandParam) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": param.name,
        "kind": param.kind,
        "required": param.required,
    }
    if param.forbidden_values:
        entry["forbidden_values"] = list(param.forbidden_values)
    if param.safe_values:
        entry["safe_values"] = list(param.safe_values)
    return entry


def _metadata_entry(name: str) -> dict[str, Any]:
    metadata = command_metadata(name)
    return {
        "effect_class": metadata.effect_class.value,
        "params": None
        if metadata.params is None
        else [_param_entry(param) for param in metadata.params],
        "state_field": metadata.state_field,
    }


def build_command_vocabulary() -> dict[str, Any]:
    """The published vocabulary document (stable, JSON-serializable)."""
    names = ControlHandler._COMMANDS  # noqa: SLF001
    return {
        "generator": _GENERATOR,
        "source": _SOURCE,
        "commands": {name: _descriptor_entry(name) for name in names},
        "metadata": {name: _metadata_entry(name) for name in names},
    }
