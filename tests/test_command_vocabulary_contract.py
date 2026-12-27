"""Command vocabulary: ``ControlHandler._COMMANDS`` vs the committed fixture.

``.github/scripts/gen-command-vocabulary.py`` writes
``contracts/command-vocabulary.json``; the vitest file
``frontend/src/lib/runtime/commands/__tests__/command-vocabulary-contract.isolated.test.ts``
checks ``intentSpecs`` in ``radio-intents.ts`` against the same fixture.

The fixture's ``metadata`` map comes from
``rigplane.web.handlers.command_metadata``. The tests below tie it to the
sources it describes: the ``forbidden`` class to ``ControlHandler._TX_COMMANDS``
and ``starts_transmission``, the state paths to the public state schema and
to the command service's own write targets.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any, Union, get_args, get_origin

import pytest
from pydantic import BaseModel

from rigplane.core.command_service import _command_target
from rigplane.web import command_vocabulary
from rigplane.web.handlers.command_metadata import (
    COMMAND_METADATA,
    UNCLASSIFIED,
    CommandMetadata,
    CommandParam,
    EffectClass,
    command_metadata,
)
from rigplane.web.handlers.control import ControlHandler, starts_transmission
from rigplane.web.runtime_helpers import _snapshot_field_public_paths
from rigplane.web.state_schema import ServerStatePublic

REPO_ROOT = Path(__file__).resolve().parents[1]
GENERATOR_PATH = REPO_ROOT / ".github" / "scripts" / "gen-command-vocabulary.py"

# A neutral value per param kind, used where a test needs some valid value.
_NEUTRAL: dict[str, Any] = {
    "boolean": False,
    "integer": 1,
    "normalized": 0.5,
    "normalized-unit": "normalized",
    "number": 1,
    "receiver": 0,
    "string": "USB",
    "vfo": "A",
    "vfo-slot": "A",
    "tuning-source": "vfo",
}
# Values tried against ``starts_transmission`` per kind.
_PROBES: dict[str, tuple[Any, ...]] = {
    "boolean": (False, True),
    "integer": (-1, 0, 1, 2, 3, 4, 255),
    "number": (0, 1, 2, 0.5),
    "normalized": (0.0, 0.5, 1.0),
    "receiver": (0, 1),
    "string": ("", "USB", "x"),
    "vfo": ("A", "B", "MAIN", "SUB"),
    "vfo-slot": ("A", "B"),
    "tuning-source": ("vfo", "memory"),
}
# Values of the wrong JSON type a client may still send; the server coerces
# many of them (``bool(...)``, ``int(...)``).
_OFF_TYPE_PROBES: tuple[Any, ...] = (
    1,
    0,
    2,
    "false",
    "true",
    None,
    1.0,
    2.0,
    True,
    False,
)
# Commands whose written path depends on a parameter other than
# ``receiver``; their metadata publishes no state path.
_PARAM_DEPENDENT_STATE = frozenset(
    {"set_vfo", "select_vfo", "set_vfo_freq", "set_rx_antenna"}
)


def _load_generator():
    spec = importlib.util.spec_from_file_location(
        "gen_command_vocabulary", GENERATOR_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _same(left: Any, right: Any) -> bool:
    """JSON value equality: booleans only equal booleans, numbers compare as numbers."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, int | float) and isinstance(right, int | float):
        return left == right
    return type(left) is type(right) and left == right


def _keys_transmitter(param: CommandParam, value: Any) -> bool:
    if any(_same(value, bad) for bad in param.forbidden_values):
        return True
    return bool(param.safe_values) and not any(
        _same(value, ok) for ok in param.safe_values
    )


def _safe_value(param: CommandParam) -> Any:
    for value in (_NEUTRAL[param.kind], *_PROBES.get(param.kind, ())):
        if not _keys_transmitter(param, value):
            return value
    raise AssertionError(f"{param.name}: no value that does not key")


def _classified() -> list[tuple[str, CommandMetadata]]:
    return [(name, command_metadata(name)) for name in sorted(ControlHandler._COMMANDS)]


def test_command_vocabulary_fixture_is_fresh() -> None:
    generator = _load_generator()
    committed = generator.FIXTURE_PATH.read_text(encoding="utf-8")
    assert committed == generator.fixture_document(), (
        "contracts/command-vocabulary.json is stale. Run "
        "`uv run python .github/scripts/gen-command-vocabulary.py` and commit the "
        "result; the frontend intent check reads the same file."
    )


def test_fixture_publishes_metadata_for_every_command() -> None:
    document = json.loads(
        (REPO_ROOT / "contracts" / "command-vocabulary.json").read_text("utf-8")
    )
    assert set(document["metadata"]) == set(document["commands"])
    set_vox = document["metadata"]["set_vox"]
    assert set_vox["effect_class"] == "switch"
    assert set_vox["params"] == [
        {"name": "on", "kind": "boolean", "required": True, "safe_values": [False]}
    ]
    assert set_vox["state_field"] == "voxOn"


def test_metadata_names_are_server_commands() -> None:
    assert set(COMMAND_METADATA) <= ControlHandler._COMMANDS


def test_set_memory_mode_requires_no_parameter() -> None:
    """MOR-5872: ``{"source": "vfo"}`` alone is a complete request, so no
    parameter of ``set_memory_mode`` is published as required; ``source`` is
    the two-value ``tuning-source`` kind."""
    params = command_metadata("set_memory_mode").params
    assert params is not None
    assert [(param.name, param.kind, param.required) for param in params] == [
        ("channel", "integer", False),
        ("group", "integer", False),
        ("recall", "boolean", False),
        ("source", "tuning-source", False),
    ]


def test_unclassified_command_is_forbidden() -> None:
    assert command_metadata("no_such_command") is UNCLASSIFIED
    assert UNCLASSIFIED.effect_class is EffectClass.FORBIDDEN
    assert UNCLASSIFIED.params is None
    generator = _load_generator()
    assert command_vocabulary._metadata_entry("no_such_command") == {
        "effect_class": "forbidden",
        "params": None,
        "state_field": None,
    }


def test_core_tx_commands_are_forbidden() -> None:
    for name in ControlHandler._TX_COMMANDS:
        assert command_metadata(name).effect_class is EffectClass.FORBIDDEN, name


@pytest.mark.parametrize(
    "name", ["set_civ_transceive", "set_civ_output_ant", "set_ref_adjust"]
)
def test_link_cutting_and_calibration_commands_are_forbidden(name: str) -> None:
    assert command_metadata(name).effect_class is EffectClass.FORBIDDEN


@pytest.mark.parametrize(
    ("name", "effect"),
    [
        ("set_powerstat", EffectClass.POWER),
        ("set_rf_power", EffectClass.POWER),
        ("set_power", EffectClass.POWER),
        ("set_drive_gain", EffectClass.POWER),
        ("set_scope_span", EffectClass.FORBIDDEN),
        ("stop_cw_text", EffectClass.SWITCH),
        ("cw_auto_tune", EffectClass.SWITCH),
    ],
)
def test_pinned_effect_classes(name: str, effect: EffectClass) -> None:
    assert command_metadata(name).effect_class is effect


def test_value_dependent_keying_matches_starts_transmission() -> None:
    """Every non-forbidden command keys only for its published values.

    Probes every param through Core's ``starts_transmission``. For values
    of the param's own kind the verdicts must be equal: a value that keys
    must be published (``forbidden_values`` / ``safe_values``) and a
    published value must key. Values of another JSON type must never be
    published as safe while Core keys on them; publishing such a value as
    keying when Core does not is the cautious side and allowed.
    """
    mismatches: list[str] = []
    for name, metadata in _classified():
        if metadata.effect_class is EffectClass.FORBIDDEN:
            continue
        assert metadata.params is not None, name
        base = {p.name: _safe_value(p) for p in metadata.params if p.required}
        if starts_transmission(name, base):
            mismatches.append(f"{name}{base}: keys with safe values")
        for param in metadata.params:
            for value in _PROBES.get(param.kind, ()):
                params = {**base, param.name: value}
                if starts_transmission(name, params) != _keys_transmitter(param, value):
                    mismatches.append(f"{name}.{param.name}={value!r}")
            for value in _OFF_TYPE_PROBES:
                params = {**base, param.name: value}
                if starts_transmission(name, params) and not _keys_transmitter(
                    param, value
                ):
                    mismatches.append(f"{name}.{param.name}={value!r} (off-type)")
    assert mismatches == []


def test_starts_transmission_names_are_forbidden_or_value_gated() -> None:
    """A command Core can key with empty params is forbidden or value-gated."""
    for name, metadata in _classified():
        if not starts_transmission(name, {}):
            continue
        gated = metadata.params is not None and any(
            p.forbidden_values or p.safe_values for p in metadata.params
        )
        assert metadata.effect_class is EffectClass.FORBIDDEN or gated, name


def _model_class(annotation: Any) -> type[BaseModel] | None:
    if get_origin(annotation) in (Union, types.UnionType):
        members = [a for a in get_args(annotation) if a is not type(None)]
        annotation = members[0] if len(members) == 1 else None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _resolves(model: type[BaseModel], path: str) -> bool:
    head, _, rest = path.partition(".")
    field = model.model_fields.get(head)
    if field is None:
        return False
    if not rest:
        return True
    child = _model_class(field.annotation)
    return child is not None and _resolves(child, rest)


def test_state_fields_resolve_in_public_state_schema() -> None:
    for name, metadata in _classified():
        state_field = metadata.state_field
        if state_field is None:
            continue
        if state_field.startswith("{receiver}."):
            assert metadata.params is not None
            assert "receiver" in {p.name for p in metadata.params}, name
            for receiver in ("main", "sub"):
                path = state_field.replace("{receiver}", receiver, 1)
                assert _resolves(ServerStatePublic, path), (name, path)
        else:
            assert "{" not in state_field, name
            assert _resolves(ServerStatePublic, state_field), (name, state_field)


def test_state_fields_match_command_service_targets() -> None:
    """Where the command service names a write target, the paths agree."""
    mismatches: list[str] = []
    for name, metadata in _classified():
        if metadata.params is None:
            continue
        params = {p.name: _NEUTRAL[p.kind] for p in metadata.params}
        target = _command_target(name, params)
        if target is None:
            continue
        public = _snapshot_field_public_paths(target)
        declared = metadata.state_field
        if declared is None:
            if public and name not in _PARAM_DEPENDENT_STATE:
                mismatches.append(f"{name}: unpublished target {public}")
            continue
        if declared.replace("{receiver}", "main", 1) not in public:
            mismatches.append(f"{name}: {declared} not in {public}")
    assert mismatches == []
