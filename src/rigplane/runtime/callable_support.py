"""Profile-derived support relations for public runtime operations.

Profiles own radio facts. Command builders own the profile keys they consume.
This module owns only the small set of public operations whose support is
derived from those two sources rather than declared directly by a profile.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeAlias

from rigplane.commands import (
    get_alc,
    get_antenna_1,
    get_antenna_2,
    get_attenuator,
    get_freq_offset,
    get_mode,
    get_rx_antenna_ant1,
    get_scope_main_sub,
    get_scope_single_dual,
    get_swr,
    scope_data_output,
    scope_main_sub,
    scope_on,
    send_cw,
    set_antenna_1,
    set_antenna_2,
    set_attenuator_level,
    set_dual_watch_off,
    set_dual_watch_on,
    set_freq_offset,
    set_rx_antenna_ant1,
    stop_cw,
)
from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles import RadioProfile, selector_one_is_sub


def _vfo_readback_for_transport(
    profile: RadioProfile, transport: RadioTransport | None
) -> str:
    """Effective VFO readback semantics for one connection (MOR-5463).

    The ONE shared resolution every 0x25/0x26 consumer uses: a profile's
    ``[vfo].readback_by_transport`` entry for the connection's transport
    wins; ``None``/``UNKNOWN``/``REMOTE`` (a backend that declares no
    transport) keeps the profile-level ``vfo_readback`` — exactly the
    pre-MOR-5463 behaviour for every profile without the table.
    """
    if transport is None:
        return profile.vfo_readback
    return profile.vfo_readback_for_transport(transport)


def main_has_own_read(
    profile: RadioProfile, transport: RadioTransport | None = None
) -> bool:
    """Whether MAIN is readable through its own 25 00 / 26 00 on this connection.

    Three profile facts, no model names: more than one receiver, the
    ``get_selected_freq`` / ``get_selected_mode`` pair declared as exactly
    ``25 00`` / ``26 00``, and the 0x25/0x26 readback on this transport not
    ``absolute`` (there the selectors name A/B slots, so 25 00 is a slot
    read, not MAIN's). This matches what the regular poll reads for MAIN
    (``runtime._state_queries`` resolves MAIN's frequency/mode to the
    selected pair everywhere except on an absolute link). Single-receiver
    profiles fail the count; non-CI-V profiles (whose command maps name no
    such CI-V pair) fail the command check.
    """
    if profile.receiver_count <= 1:
        return False
    if _vfo_readback_for_transport(profile, transport) == "absolute":
        return False
    command_map = profile.command_map
    if command_map is None:
        return False
    if not command_map.has("get_selected_freq"):
        return False
    if not command_map.has("get_selected_mode"):
        return False
    return tuple(command_map.get("get_selected_freq")) == (
        0x25,
        0x00,
    ) and tuple(command_map.get("get_selected_mode")) == (0x26, 0x00)


def is_main_addressed(
    profile: RadioProfile, transport: RadioTransport | None = None
) -> bool:
    """Whether plain 00/01/03/04 frames say nothing about MAIN here.

    This is :func:`main_has_own_read` plus a ``selected_unselected``
    readback on this transport. It decides ONLY whether
    ``CivRuntime._plain_frame_files_main`` keeps such a frame out of MAIN:
    the frame names the panel-selected receiver without saying which. On a
    profile without that readback (IC-7610, IC-9700) the frames are still
    filed under the last known selection, because MAIN's display follows
    the dial through them.
    """
    return main_has_own_read(profile, transport) and (
        _vfo_readback_for_transport(profile, transport) == "selected_unselected"
    )


def _absolute_vfo_frequency_readback(
    profile: RadioProfile, transport: RadioTransport | None = None
) -> bool:
    """The profile polls both A/B slot frequencies as separate leaves.

    With a transport, the transport-scoped readback must also be
    ``absolute`` (MOR-5463): on a link whose 0x25 selectors mean
    selected/unselected the same polled leaves are NOT slot frequencies.
    Without one (profile-only callers, backends with no declared
    transport) the polled-leaves derivation alone decides, as before.
    """
    acquisition = profile.state_acquisition
    if not (
        profile.protocol_type == "civ"
        and profile.vfo_scheme == "ab"
        and acquisition is not None
        and all(
            acquisition.capability_for(
                FieldPath.vfo_slot("main", slot, "freq_mode", "freq_hz")
            ).can_poll
            for slot in ("A", "B")
        )
    ):
        return False
    if transport is None or transport in (
        RadioTransport.UNKNOWN,
        RadioTransport.REMOTE,
    ):
        return True
    return _vfo_readback_for_transport(profile, transport) == "absolute"


CommandBuilder: TypeAlias = Callable[..., object]


@dataclass(frozen=True, slots=True)
class BuilderAllOf:
    """An operation requiring every listed command builder."""

    operation: str
    builders: tuple[CommandBuilder, ...]
    kind: Literal["alias", "composite"]


@dataclass(frozen=True, slots=True)
class Capability:
    """An operation derived from one profile capability fact."""

    operation: str
    capability: str


@dataclass(frozen=True, slots=True)
class Protocol:
    """An operation derived from the profile protocol family."""

    operation: str
    protocol: str


@dataclass(frozen=True, slots=True)
class RelativeVfoCommands:
    """A single-RX A/B relative write requiring profile wire commands."""

    operation: str
    commands: tuple[str, ...]


SupportRelation: TypeAlias = BuilderAllOf | Capability | Protocol | RelativeVfoCommands

_SCOPE_BUILDERS = (scope_on, scope_data_output)

BUILDER_RELATIONS: tuple[BuilderAllOf, ...] = (
    BuilderAllOf("disable_scope", (scope_data_output,), "composite"),
    BuilderAllOf("get_alc_meter", (get_alc,), "alias"),
    BuilderAllOf("get_antenna_1", (get_antenna_1,), "alias"),
    BuilderAllOf("get_antenna_2", (get_antenna_2,), "alias"),
    BuilderAllOf("get_attenuator_level", (get_attenuator,), "alias"),
    BuilderAllOf("get_repeater_offset", (get_freq_offset,), "alias"),
    BuilderAllOf("get_rx_antenna_ant1", (get_rx_antenna_ant1,), "alias"),
    BuilderAllOf("get_scope_dual", (get_scope_single_dual,), "alias"),
    BuilderAllOf("get_scope_receiver", (get_scope_main_sub,), "alias"),
    BuilderAllOf("get_swr_meter", (get_swr,), "alias"),
    BuilderAllOf("send_cw_text", (send_cw,), "alias"),
    BuilderAllOf("set_antenna_1", (set_antenna_1,), "alias"),
    BuilderAllOf("set_antenna_2", (set_antenna_2,), "alias"),
    BuilderAllOf("set_attenuator_level", (set_attenuator_level,), "alias"),
    BuilderAllOf("set_repeater_offset", (set_freq_offset,), "alias"),
    BuilderAllOf("set_rx_antenna_ant1", (set_rx_antenna_ant1,), "alias"),
    BuilderAllOf("set_scope_receiver", (scope_main_sub,), "alias"),
    BuilderAllOf("stop_cw_text", (stop_cw,), "alias"),
    BuilderAllOf("enable_scope", _SCOPE_BUILDERS, "composite"),
    BuilderAllOf("capture_scope_frame", _SCOPE_BUILDERS, "composite"),
    BuilderAllOf("capture_scope_frames", _SCOPE_BUILDERS, "composite"),
    BuilderAllOf("get_mode_info", (get_mode,), "composite"),
    BuilderAllOf(
        "set_dual_watch",
        (set_dual_watch_on, set_dual_watch_off),
        "composite",
    ),
)

AUDIO_OPERATIONS: frozenset[str] = frozenset(
    {
        "start_audio_rx_opus",
        "start_audio_rx_pcm",
        "stop_audio_rx_opus",
        "stop_audio_rx_pcm",
        "start_audio_tx_opus",
        "start_audio_tx_pcm",
        "push_audio_tx_opus",
        "push_audio_tx_pcm",
        "stop_audio_tx_opus",
        "stop_audio_tx_pcm",
    }
)

EXCLUDED_OPERATIONS: frozenset[str] = frozenset(
    {"set_scope_dual", "get_mode_enum", "get_memory_mode"}
)

# ``profile.split_tx_target`` values that route split-TX reads/writes
# through the declared unselected-role CI-V 0x25/0x26 commands on a
# dual-receiver profile: ``sub_receiver`` (selector 01 is the SUB band)
# and ``main_unselected`` (selector 01 is the unselected VFO inside
# MAIN; the independent SUB receiver is never touched). ``none`` — the
# default, and any unknown value — fails closed to the single-receiver
# scheme (MOR-3754).
_DUAL_SPLIT_TX_TARGETS: frozenset[str] = frozenset({"main_unselected", "sub_receiver"})

# Unselected-role commands a dual-receiver split-TX write needs. A GET
# declaration never licenses the matching SET; the single-receiver
# scheme keeps its own all-four-commands requirement.
_DUAL_SPLIT_TX_COMMANDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "write_relative_vfo_frequency": (
            "set_unselected_freq",
            "get_unselected_freq",
        ),
        "write_relative_vfo_mode": (
            "set_unselected_mode",
            "get_unselected_mode",
            "get_unselected_freq",
        ),
    }
)


def split_tx_routes_unselected_selector(profile: RadioProfile) -> bool:
    """Whether split-TX I/O routes via the unselected-role 0x25/0x26 commands.

    True only on a dual-receiver profile that explicitly declares where
    split TX lives (``split_tx_target`` in ``_DUAL_SPLIT_TX_TARGETS``).
    Never derived from the absence of another key: a missing or unknown
    value fails closed.
    """
    return (
        profile.receiver_count >= 2
        and getattr(profile, "split_tx_target", "none") in _DUAL_SPLIT_TX_TARGETS
    )


def unselected_selector_is_sub(profile: RadioProfile) -> bool:
    """Whether CI-V 0x25/0x26 selector 01 is the physical SUB receiver
    (:func:`rigplane.profiles.selector_one_is_sub`)."""
    target = getattr(profile, "split_tx_target", "none")
    is_sub: bool = selector_one_is_sub(profile.receiver_count, target)
    return is_sub


def _validate_relations(
    relations: Iterable[SupportRelation],
) -> tuple[SupportRelation, ...]:
    """Validate relation shape before publishing the immutable registry."""
    checked = tuple(relations)
    operations = [relation.operation for relation in checked]
    if len(operations) != len(set(operations)):
        raise ValueError("callable-support relation operations must be unique")
    for relation in checked:
        if not isinstance(relation, BuilderAllOf):
            continue
        if not relation.builders:
            raise ValueError(f"{relation.operation} has no command builders")
        for builder in relation.builders:
            if not callable(getattr(builder, "cmd_map_key", None)):
                raise ValueError(
                    f"{relation.operation} builder {builder!r} has no callable cmd_map_key"
                )
    return checked


_RELATIONS = _validate_relations(
    (
        *BUILDER_RELATIONS,
        *(Capability(operation, "audio") for operation in AUDIO_OPERATIONS),
        Protocol("send_civ", "civ"),
        RelativeVfoCommands(
            "write_relative_vfo_frequency",
            (
                "set_selected_freq",
                "get_selected_freq",
                "set_unselected_freq",
                "get_unselected_freq",
            ),
        ),
        RelativeVfoCommands(
            "write_relative_vfo_mode",
            ("set_unselected_mode", "get_unselected_mode", "get_unselected_freq"),
        ),
    )
)
CALLABLE_RELATIONS: Mapping[str, SupportRelation] = MappingProxyType(
    {relation.operation: relation for relation in _RELATIONS}
)

if len(CALLABLE_RELATIONS) != 36:  # pragma: no cover - import-time invariant
    raise ValueError("callable-support registry must contain exactly 36 operations")
if set(CALLABLE_RELATIONS) & EXCLUDED_OPERATIONS:  # pragma: no cover
    raise ValueError("excluded operations must not have callable-support relations")


def _builder_command_name(builder: CommandBuilder, profile: RadioProfile) -> str | None:
    """Resolve a builder's profile key, failing closed on invalid metadata."""
    key_resolver = getattr(builder, "cmd_map_key", None)
    if not callable(key_resolver) or profile.command_map is None:
        return None
    try:
        name = key_resolver(profile.command_map)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return name if isinstance(name, str) and name else None


def _relation_supported(
    relation: SupportRelation,
    profile: RadioProfile,
    relation_names: set[str],
    transport: RadioTransport | None = None,
) -> bool:
    """Evaluate one relation against only profile and builder facts."""
    if isinstance(relation, BuilderAllOf):
        names = tuple(
            _builder_command_name(builder, profile) for builder in relation.builders
        )
        return all(
            name is not None
            and name not in relation_names
            and profile.supports_command(name)
            for name in names
        )
    if isinstance(relation, Capability):
        return bool(profile.supports_capability(relation.capability))
    if isinstance(relation, RelativeVfoCommands):
        command_map = profile.command_map
        if command_map is None:
            return False
        if split_tx_routes_unselected_selector(profile):
            dual_commands = _DUAL_SPLIT_TX_COMMANDS.get(relation.operation)
            return dual_commands is not None and all(
                command_map.has(name) and profile.supports_command(name)
                for name in dual_commands
            )
        return (
            profile.receiver_count == 1
            and profile.vfo_scheme == "ab"
            and _vfo_readback_for_transport(profile, transport) == "selected_unselected"
            and all(
                command_map.has(name) and profile.supports_command(name)
                for name in relation.commands
            )
        )
    return bool(profile.protocol_type == relation.protocol)


#: Operations that go away with a capability the profile withholds on one
#: transport (``[capabilities.transport_gaps]``).
_GAPPED_OPERATIONS: Mapping[str, str] = MappingProxyType(
    {"get_data_mode": "data_mode", "set_data_mode": "data_mode"}
)


def supports_callable(
    profile: RadioProfile,
    operation: str,
    transport: RadioTransport | None = None,
) -> bool:
    """Return support from explicit profile facts or one registered relation.

    *transport* is the connection's transport when the caller has a live
    radio (MOR-5463); without it the profile-level facts decide, as before.
    """
    if operation in profile.absent_command_names:
        return False
    if transport is not None and _GAPPED_OPERATIONS.get(
        operation
    ) in profile.transport_capability_gaps.for_transport(transport):
        return False
    # MOR-3678: typed CW text needs the profile's cw_text, not just send_cw.
    if operation == "send_cw_text" and not profile.cw_text.supported:
        return False
    if profile.supports_command(operation):
        return True
    relation = CALLABLE_RELATIONS.get(operation)
    if relation is None:
        return False
    return _relation_supported(
        relation, profile, set(CALLABLE_RELATIONS), transport=transport
    )


def supports_explicit_callable(
    operation: str,
    supported_operations: Collection[str],
    executable: Callable[[str], bool],
) -> bool:
    """Evaluate an external provider's explicit support declaration safely."""
    return operation in supported_operations and executable(operation)
