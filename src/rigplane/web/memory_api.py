"""``GET /api/v1/memories``: query parsing and the JSON shape (MOR-3627).

Pure helpers: the server method owns the radio access and the HTTP replies.
The response body is a typed wire contract (``MemoryPagePayload`` and the
nested ``MemoryEntryPayload``/``MemoryBlockPayload``); the HTTP consumer's
DTO (``frontend/src/lib/types/memory-list.ts``) declares the same fields.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, NotRequired, Self, TypedDict

from rigplane.commands._memory_edit import editable_memory_fields
from rigplane.core.memory_change import (
    MemoryChange,
    MemoryChangeOutcome,
    MemoryChangeReason,
    MemoryChangeResult,
    MemoryClearSlot,
    MemoryCopyFrom,
    MemoryEdit,
    MemoryRestore,
)
from rigplane.core.types import (
    MemoryBlock,
    MemoryEntry,
    MemoryProfile,
    RepeaterShiftDirection,
    ToneSquelchType,
)

DEFAULT_PAGE = 25
MAX_PAGE = 50

DuplexValue = Literal["simplex", "plus", "minus"]

#: One slot's read state (MOR-6209): ``stored`` is a decoded record,
#: ``empty`` is the radio's own "nothing here" answer for that address, and
#: ``unreadable`` is a slot the radio answered but whose record cannot be
#: decoded. A client treats a status it does not know as ``unreadable``.
MemorySlotStatus = Literal["stored", "empty", "unreadable"]

#: What one stored record of a radio carries (MOR-6209): the window hides a
#: column whose name is absent here. ``tone``/``tsql`` are the tone values,
#: ``toneMode`` the tone mode alone (a radio can carry the mode without the
#: values); ``split`` comes from the record's select byte.
MemoryField = Literal[
    "name",
    "frequency",
    "mode",
    "filter",
    "dataMode",
    "duplex",
    "offset",
    "toneMode",
    "tone",
    "tsql",
    "dtcs",
    "split",
]

#: The canonical order ``page_payload`` lists ``fields`` in.
_MEMORY_FIELD_ORDER: tuple[MemoryField, ...] = (
    "name",
    "frequency",
    "mode",
    "filter",
    "dataMode",
    "duplex",
    "offset",
    "toneMode",
    "tone",
    "tsql",
    "dtcs",
    "split",
)

#: Write-layout encodings mapped to the record fields they carry (MOR-6209):
#: ``fields`` comes from the same record layout the profile's write path
#: uses, so an Icom layout that gains read support later gets the right
#: fields with no code change. ``fixed`` bytes (digital squelch, DV code,
#: call signs) carry nothing the read model exposes.
_ENCODING_FIELDS: dict[str, tuple[MemoryField, ...]] = {
    "frequency": ("frequency",),
    "mode": ("mode",),
    "mode_bcd": ("mode",),
    "filter": ("filter",),
    "data_mode": ("dataMode",),
    "data_tone": ("dataMode", "toneMode"),
    "duplex_tone": ("duplex", "toneMode"),
    "tone": ("tone",),
    "tone_hz_bcd": ("tone",),
    "tsql": ("tsql",),
    "tsql_hz_bcd": ("tsql",),
    "dtcs": ("dtcs",),
    "duplex_offset": ("offset",),
    "name": ("name",),
    "name_nul": ("name",),
    "select": (),  # its split bit is claimed where the decoder reads it, see below
    "scan": (),
    "fixed": (),
}

#: What the Yaesu MR/MT codec carries (MOR-6209): the MR answer's mode,
#: shift and tone-mode codes plus the MT tag. It carries a tone mode but
#: no tone values, and no offset, DTCS, filter or second block — see
#: ``backends/yaesu_cat/memory.py: memory_entry_from_cat``.
_YAESU_MR_MT_FIELDS: tuple[MemoryField, ...] = (
    "name",
    "frequency",
    "mode",
    "dataMode",
    "duplex",
    "toneMode",
)

#: The page's name of each :class:`MemoryEdit` field.
_EDIT_FIELDS: dict[str, MemoryField] = {
    "name": "name",
    "frequency_hz": "frequency",
    "mode": "mode",
    "filter": "filter",
    "data_mode": "dataMode",
    "duplex": "duplex",
    "offset_hz": "offset",
    "tone_mode": "toneMode",
    "tone_centihz": "tone",
    "tsql_centihz": "tsql",
    "dtcs_code": "dtcs",
}

_DUPLEX: dict[RepeaterShiftDirection, DuplexValue] = {
    RepeaterShiftDirection.SIMPLEX: "simplex",
    RepeaterShiftDirection.PLUS: "plus",
    RepeaterShiftDirection.MINUS: "minus",
}


class MemoryRangePayload(TypedDict):
    """An inclusive ``first``/``last`` bound pair of the page response."""

    first: int
    last: int


class MemoryBlockPayload(TypedDict):
    """The second (TX/split) channel block of a stored entry (MOR-3648).

    Carried so a read-modify-write sees what the write API cannot set
    instead of silently losing it.
    """

    frequencyHz: int
    mode: str
    filter: int
    dataMode: bool
    duplex: DuplexValue | None
    offsetHz: int
    toneMode: str | None
    toneCentiHz: int
    tsqlCentiHz: int
    dtcsCode: int
    dtcsPolarity: int


class MemoryEntryPayload(TypedDict):
    """One slot as JSON; an empty slot carries only its address.

    The MOR-3648 additions -- ``filter``, ``dtcsPolarity``, ``split`` and
    ``txBlock`` -- are contract fields, typed here, not re-guessed dict
    keys at the consumer. ``status`` (MOR-6209) is always present; an
    unreadable slot carries only its address, ``empty`` false and
    ``status`` ``"unreadable"``.
    """

    group: int
    channel: int
    empty: bool
    status: MemorySlotStatus
    name: NotRequired[str]
    frequencyHz: NotRequired[int | None]
    mode: NotRequired[str | None]
    dataMode: NotRequired[bool]
    duplex: NotRequired[DuplexValue | None]
    offsetHz: NotRequired[int | None]
    toneMode: NotRequired[str | None]
    toneCentiHz: NotRequired[int | None]
    tsqlCentiHz: NotRequired[int | None]
    dtcsCode: NotRequired[int | None]
    filter: NotRequired[int | None]
    dtcsPolarity: NotRequired[int | None]
    split: NotRequired[bool]
    txBlock: NotRequired[MemoryBlockPayload | None]
    # The value ``memory_change`` must name; only where changes are allowed.
    revision: NotRequired[str]


class MemoryPagePayload(TypedDict):
    """The response body: the profile's bounds plus the requested page.

    ``fields`` (MOR-6209) says what a stored record of this radio carries;
    the window hides the columns whose names are absent. ``editable``
    (MOR-6206) is there only when ``memory_change`` is allowed for this
    radio, and names the fields an edit can take.
    """

    addressing: Literal["group_channel", "band_channel", "channel"]
    group: int
    groups: MemoryRangePayload
    channels: MemoryRangePayload
    recall: bool
    fields: list[MemoryField]
    editable: NotRequired[list[MemoryField]]
    entries: list[MemoryEntryPayload]


#: The query keys of ``GET /api/v1/memories``: the published allowlist
#: (MOR-4252). Core's own parse stays lenient for released clients — it
#: ignores keys outside this set — but a gateway may refuse them; either
#: way this set is the single source both sides track. Add a key here
#: AND in :class:`MemoriesQuery` when the endpoint grows one;
#: ``tests/contracts/test_query_contracts.py`` fails when the two drift
#: apart.
MEMORIES_QUERY_KEYS: Final[frozenset[str]] = frozenset({"count", "group", "start"})


@dataclass(frozen=True, slots=True)
class MemoriesQuery:
    """The published query contract of ``GET /api/v1/memories`` (MOR-4252).

    One definition, two acceptance levels:

    * :meth:`accept` — Core's own parse, kept lenient for released
      clients: keys outside :data:`MEMORIES_QUERY_KEYS` are ignored, a
      repeated key keeps its first value, and a non-integer value is a
      ``ValueError``. ``None`` fields take the server's defaults
      (the profile's first group/channel, ``DEFAULT_PAGE``).
    * :meth:`parse` — the strict contract a gateway may enforce: only
      :data:`MEMORIES_QUERY_KEYS`, each key at most once, every value an
      integer, and ``count`` within ``1..MAX_PAGE``. Returns ``None`` on
      any violation. The ``group``/``start`` bounds depend on the radio
      profile, which only the producer knows; they stay with
      :func:`parse_memory_query`.
    """

    group: int | None = None
    start: int | None = None
    count: int | None = None

    @staticmethod
    def _int(values: list[str], name: str) -> int:
        try:
            return int(values[0])
        except ValueError:
            raise ValueError(f"{name} must be an integer") from None

    @classmethod
    def accept(cls, query: Mapping[str, list[str]]) -> Self:
        """Core's own acceptance (lenient; see the class docstring)."""
        return cls(
            group=(cls._int(raw, "group") if (raw := query.get("group")) else None),
            start=(cls._int(raw, "start") if (raw := query.get("start")) else None),
            count=(cls._int(raw, "count") if (raw := query.get("count")) else None),
        )

    @classmethod
    def parse(cls, query: Mapping[str, list[str]]) -> Self | None:
        """The strict gateway-grade contract; ``None`` means refuse."""
        if any(key not in MEMORIES_QUERY_KEYS for key in query):
            return None
        values: dict[str, int] = {}
        for name, raw in query.items():
            if len(raw) != 1:
                return None
            try:
                values[name] = int(raw[0])
            except ValueError:
                return None
        count = values.get("count")
        if count is not None and not 1 <= count <= MAX_PAGE:
            return None
        return cls(group=values.get("group"), start=values.get("start"), count=count)


def parse_memory_query(
    query: Mapping[str, list[str]], memory: MemoryProfile
) -> tuple[int, list[int]]:
    """Return ``(group, channels)`` for ``?group=&start=&count=``.

    Parses through :class:`MemoriesQuery` — the published contract
    (:data:`MEMORIES_QUERY_KEYS`) is the single source — then applies the
    profile's bounds. Defaults to the first group, the first channel and
    ``DEFAULT_PAGE`` channels; the page is clipped at the profile's last
    channel. Anything outside the profile's bounds is a ``ValueError``.
    """
    parsed = MemoriesQuery.accept(query)
    group = parsed.group if parsed.group is not None else memory.first_group
    start = parsed.start if parsed.start is not None else memory.first_channel
    count = parsed.count if parsed.count is not None else DEFAULT_PAGE
    if not memory.first_group <= group <= memory.last_group:
        raise ValueError(
            f"group must be {memory.first_group}-{memory.last_group}, got {group}"
        )
    if not memory.first_channel <= start <= memory.last_channel:
        raise ValueError(
            f"start must be {memory.first_channel}-{memory.last_channel}, got {start}"
        )
    if not 1 <= count <= MAX_PAGE:
        raise ValueError(f"count must be 1-{MAX_PAGE}, got {count}")
    return group, list(range(start, min(start + count, memory.last_channel + 1)))


def _block_payload(block: MemoryBlock) -> MemoryBlockPayload:
    """The second (TX/split) channel block as JSON (MOR-3648)."""
    return {
        "frequencyHz": block.frequency_hz,
        "mode": block.mode,
        "filter": block.filter,
        "dataMode": block.data_mode,
        "duplex": _DUPLEX.get(block.duplex) if block.duplex is not None else None,
        "offsetHz": block.offset_hz,
        "toneMode": block.tone_mode.value if block.tone_mode else None,
        "toneCentiHz": block.tone_centihz,
        "tsqlCentiHz": block.tsql_centihz,
        "dtcsCode": block.dtcs_code,
        "dtcsPolarity": block.dtcs_polarity,
    }


def entry_payload(entry: MemoryEntry) -> MemoryEntryPayload:
    """One slot as JSON; an empty slot carries only its address.

    An unreadable slot (MOR-6209) carries only its address, with ``empty``
    false: the radio answered the slot, so it is neither stored nor free.
    """
    if entry.unreadable:
        return {
            "group": entry.group,
            "channel": entry.channel,
            "empty": False,
            "status": "unreadable",
        }
    payload: MemoryEntryPayload = {
        "group": entry.group,
        "channel": entry.channel,
        "empty": entry.empty,
        "status": "empty" if entry.empty else "stored",
    }
    if entry.revision is not None:
        payload["revision"] = entry.revision
    if entry.empty:
        return payload
    payload.update(
        {
            "name": entry.name,
            "frequencyHz": entry.frequency_hz,
            "mode": entry.mode,
            "dataMode": entry.data_mode,
            "duplex": _DUPLEX.get(entry.duplex) if entry.duplex is not None else None,
            "offsetHz": entry.offset_hz,
            "toneMode": entry.tone_mode.value if entry.tone_mode else None,
            "toneCentiHz": entry.tone_centihz,
            "tsqlCentiHz": entry.tsql_centihz,
            "dtcsCode": entry.dtcs_code,
            # MOR-3648: what a read-modify-write must not silently lose.
            "filter": entry.filter,
            "dtcsPolarity": entry.dtcs_polarity,
            "split": entry.split,
            "txBlock": (
                _block_payload(entry.tx_block) if entry.tx_block is not None else None
            ),
        }
    )
    return payload


def fields_for_memory(memory: MemoryProfile) -> list[MemoryField]:
    """What a stored record of this radio carries (MOR-6209).

    From the profile's own memory write layout -- the same record
    description the write path encodes -- so a layout that gains read
    support later reports the right fields with no code change, except
    ``split``: the read decoder reads that bit only from the group+channel
    record (``parse_memory_entry``) and refuses it in every other. A
    profile with no write layout is the Yaesu MR/MT shape: what that codec
    carries, a tone mode but no tone values.
    """
    if memory.write_layout is None:
        return list(_YAESU_MR_MT_FIELDS)
    carried: set[MemoryField] = set()
    for field in memory.write_layout.fields:
        carried.update(_ENCODING_FIELDS.get(field.encoding, ()))
    if memory.addressing == "group_channel":
        carried.add("split")  # where the decoder reads the select byte's split bit
    return [name for name in _MEMORY_FIELD_ORDER if name in carried]


def page_payload(
    memory: MemoryProfile, group: int, entries: list[MemoryEntry]
) -> MemoryPagePayload:
    """The response body: the profile's bounds plus the requested page."""
    payload: MemoryPagePayload = {
        "addressing": memory.addressing,
        "group": group,
        "groups": {"first": memory.first_group, "last": memory.last_group},
        "channels": {"first": memory.first_channel, "last": memory.last_channel},
        "recall": memory.recall,
        "fields": fields_for_memory(memory),
        "entries": [entry_payload(entry) for entry in entries],
    }
    if memory.record_changes_proven:
        editable = editable_memory_fields(memory)
        payload["editable"] = [
            field for name, field in _EDIT_FIELDS.items() if name in editable
        ]
    return payload


# --- One checked change of one slot (MOR-6206, MOR-6207) --------------------

_DUPLEX_BY_VALUE = {value: shift for shift, value in _DUPLEX.items()}

#: ``edit`` keys of the change request: the record field each one names and
#: the JSON type it takes. The keys are those of :class:`MemoryEntryPayload`.
_EDIT_KEYS: Final[dict[str, tuple[str, type]]] = {
    "name": ("name", str),
    "frequencyHz": ("frequency_hz", int),
    "mode": ("mode", str),
    "filter": ("filter", int),
    "dataMode": ("data_mode", bool),
    "duplex": ("duplex", str),
    "offsetHz": ("offset_hz", int),
    "toneMode": ("tone_mode", str),
    "toneCentiHz": ("tone_centihz", int),
    "tsqlCentiHz": ("tsql_centihz", int),
    "dtcsCode": ("dtcs_code", int),
}


@dataclass(frozen=True, slots=True)
class MemoryChangeRequest:
    """``memory_change``: one slot, the revision the client saw, one action.

    ``{"group", "channel", "expected", "action", ...}`` where ``action`` is
    ``edit`` (with ``edit``: the changed fields only), ``copy`` (with
    ``source``: ``{"group", "channel", "revision"}``), ``restore`` (with
    ``revision``) or ``clear``. The slot address is bounded by the caller,
    which knows the profile.
    """

    group: int
    channel: int
    expected: str
    change: MemoryChange

    @classmethod
    def parse(cls, params: Mapping[str, Any]) -> Self:
        """The typed request; ``ValueError`` names what is wrong."""
        action = params.get("action")
        change: MemoryChange
        match action:
            case "clear":
                extra: set[str] = set()
                change = MemoryClearSlot()
            case "restore":
                extra = {"revision"}
                change = MemoryRestore(_typed(params, "revision", str))
            case "copy":
                extra = {"source"}
                source = _typed(params, "source", dict)
                _only_keys(source, {"group", "channel", "revision"}, "source")
                change = MemoryCopyFrom(
                    _typed(source, "group", int),
                    _typed(source, "channel", int),
                    _typed(source, "revision", str),
                )
            case "edit":
                extra = {"edit"}
                change = _parse_edit(_typed(params, "edit", dict))
            case _:
                raise ValueError("action must be edit, copy, restore or clear")
        _only_keys(
            params, {"group", "channel", "expected", "action"} | extra, "memory_change"
        )
        return cls(
            _typed(params, "group", int),
            _typed(params, "channel", int),
            _typed(params, "expected", str),
            change,
        )


class MemoryChangePayload(TypedDict):
    """The answer to ``memory_change``; every key is always present."""

    outcome: MemoryChangeOutcome
    reason: MemoryChangeReason | None
    detail: str | None
    entry: MemoryEntryPayload | None
    revision: str | None
    keptRevision: str | None


def change_payload(result: MemoryChangeResult) -> MemoryChangePayload:
    """One change result as JSON."""
    return {
        "outcome": result.outcome,
        "reason": result.reason,
        "detail": result.detail,
        "entry": None if result.entry is None else entry_payload(result.entry),
        "revision": result.revision,
        "keptRevision": result.kept_revision,
    }


def _typed(params: Mapping[str, Any], key: str, kind: type) -> Any:
    """``params[key]`` of exactly this JSON type (``true`` is not a number)."""
    if type(value := params.get(key)) is not kind:
        raise ValueError(f"{key} must be {kind.__name__}, got {value!r}")
    return value


def _only_keys(params: Mapping[str, Any], allowed: set[str], where: str) -> None:
    if unknown := params.keys() - allowed:
        raise ValueError(f"unknown {where} field: {', '.join(sorted(unknown))}")


def _parse_edit(raw: Mapping[str, Any]) -> MemoryEdit:
    _only_keys(raw, set(_EDIT_KEYS), "edit")
    if not raw:
        raise ValueError("edit names no field to change")
    changes: dict[str, Any] = {}
    for key in raw:
        name, kind = _EDIT_KEYS[key]
        value = _typed(raw, key, kind)
        if key == "duplex":
            if value not in _DUPLEX_BY_VALUE:
                raise ValueError(f"unknown duplex {value!r}")
            value = _DUPLEX_BY_VALUE[value]
        elif key == "toneMode":
            value = ToneSquelchType(value)
        changes[name] = value
    return MemoryEdit(**changes)
