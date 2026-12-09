"""StateStore projection for the TCI adapter (MOR-3821 C1, spec 5.4/5.5).

One shared object per server: :meth:`TciNotifier.init_burst` renders the
init burst (spec 5.4), :meth:`TciNotifier.refresh` maps a
``StateStore`` delta to the notification lines the leaf broadcasts.
Every read is store-first with a radio fallback and a documented default,
so a burst never fails before the first acquisition lands.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ..audio.route import profile_data_mode_count
from ..core.state_pipeline_contracts import FieldPath
from ..core.state_store import SnapshotDelta, StateStore
from ..core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt, project_observed_ptt
from ..profiles import RadioProfile
from ..profiles.mode_resolution import native_mode_name, resolve_mode
from .commands import (
    CANONICAL_TCI_MODE_ORDER,
    TCI_CHANNELS_COUNT,
    TCI_PROTOCOL_NAME,
    TCI_PROTOCOL_VERSION,
    TCI_TO_CORE_MODE,
    TCI_TRX_COUNT,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AdapterState",
    "READ_PATHS",
    "TciNotifier",
    "announced_modulations",
    "authority_keyed",
    "drive_percent",
    "project_native_modulation",
    "project_state",
    "store_power_to_percent",
    "supports_data_mode",
    "tx_role_raw",
    "tx_role_tci",
]

#: Candidate store paths the burst and notifications project, in lookup
#: order. Production publishes two vocabularies: the Yaesu acquisition
#: path uses ``active("main"/"sub")``, the Icom CI-V path uses numeric
#: receiver ids (``active("0"/"1")``), and the single-receiver /
#: ``main_unselected`` topologies publish the unselected TX tuple under
#: ``unselected("0", ...)`` (``runtime/_civ_rx.py``). The projection tries
#: each candidate in order (mirroring the rigctld seat's alias handling),
#: so one layer serves every backend with no model branches.
_FREQ_A_PATHS: tuple[FieldPath, ...] = (
    FieldPath.active("main", "freq_mode", "freq_hz"),
    FieldPath.active("0", "freq_mode", "freq_hz"),
)
_FREQ_B_PATHS: tuple[FieldPath, ...] = (
    FieldPath.unselected("0", "freq_mode", "freq_hz"),
    FieldPath.active("1", "freq_mode", "freq_hz"),
    FieldPath.active("sub", "freq_mode", "freq_hz"),
)
_MODE_A_PATHS: tuple[FieldPath, ...] = (
    FieldPath.active("main", "freq_mode", "mode"),
    FieldPath.active("0", "freq_mode", "mode"),
)
_DATA_A_PATHS: tuple[FieldPath, ...] = (
    FieldPath.active("main", "freq_mode", "data_mode"),
    FieldPath.active("0", "freq_mode", "data_mode"),
)
_MODE_B_PATHS: tuple[FieldPath, ...] = (
    FieldPath.unselected("0", "freq_mode", "mode"),
    FieldPath.active("1", "freq_mode", "mode"),
    FieldPath.active("sub", "freq_mode", "mode"),
)
_DATA_B_PATHS: tuple[FieldPath, ...] = (
    FieldPath.unselected("0", "freq_mode", "data_mode"),
    FieldPath.active("1", "freq_mode", "data_mode"),
    FieldPath.active("sub", "freq_mode", "data_mode"),
)
_SPLIT_PATH = FieldPath.global_("tx_state", "split")
_RIT_FREQ_PATH = FieldPath.global_("operator_controls", "rit_freq")
_RIT_ON_PATH = FieldPath.global_("tx_state", "rit_on")
_RIT_TX_PATH = FieldPath.global_("tx_state", "rit_tx")
_POWER_PATH = FieldPath.global_("operator_controls", "power_level")

#: Every store path a TCI read can project: the adapter handler asks
#: acquisition to refresh exactly these (instead of an empty request,
#: which the scheduler rejects), because :func:`project_state` reads
#: exactly these on every read.
READ_PATHS: tuple[FieldPath, ...] = (
    *_FREQ_A_PATHS,
    *_FREQ_B_PATHS,
    *_MODE_A_PATHS,
    *_DATA_A_PATHS,
    *_MODE_B_PATHS,
    *_DATA_B_PATHS,
    _SPLIT_PATH,
    _RIT_FREQ_PATH,
    _RIT_ON_PATH,
    _RIT_TX_PATH,
    _POWER_PATH,
    OBSERVED_PTT_PATH,
)


@dataclass(frozen=True)
class AdapterState:
    """Everything one burst or notification round renders."""

    freq_a: int
    freq_b: int
    modulation: str
    data_a: int
    modulation_b: str
    data_b: int
    split: bool
    rit_freq: int
    rit_on: bool
    rit_tx: bool
    drive: int
    ptt: bool


def _store_value(store: StateStore, path: FieldPath) -> Any:
    """The store value, or a miss marker that is never a real reading."""
    try:
        return store.snapshot().field(path).value
    except KeyError:
        return None


def _store_first(store: StateStore, paths: tuple[FieldPath, ...]) -> Any:
    """The first published candidate value, or None when all miss."""
    snapshot = store.snapshot()
    for path in paths:
        try:
            return snapshot.field(path).value
        except KeyError:
            continue
    return None


def project_native_modulation(
    profile: RadioProfile | None, mode: object, data: int
) -> str | None:
    """Map a native mode and its DATA state to a TCI modulation."""
    native = native_mode_name(profile, mode)
    if native is None:
        return None
    if profile is not None:
        entry = profile.mode_entries.get(native)
        if entry is not None and entry.data_partner is not None:
            native, data = entry.data_partner, 1
        if native in profile.mode_families.get("cw", ()):
            native = "CW"
        entry = profile.mode_entries.get(native)
        native = (entry.hamlib if entry else None) or native
    base = _TCI_BASE_NAMES.get(native, native)
    return _TCI_BY_CORE_MODE.get((base, bool(data)))


_TCI_BASE_NAMES = {
    "CW-R": "CW",
    "CW_R": "CW",
    "CWR": "CW",
    "AM-N": "AM",
    "AMN": "AM",
    "FM-N": "FM",
    "FMN": "FM",
}
_TCI_BY_CORE_MODE = {
    (mode.name, data): name for name, (mode, data) in TCI_TO_CORE_MODE.items()
}


def supports_data_mode(radio: Any) -> bool:
    """Whether the radio implements the DATA-mode command.

    Same probe ``rigctld`` uses (``RigctldHandler._supports_data_mode``),
    kept local because the adapter may not import the sibling ``rigctld``
    seat (``independence-top``): a name-only command query first, the
    method's presence for radios predating ``supports_command``.
    """
    supports = getattr(radio, "supports_command", None)
    if callable(supports):
        try:
            return bool(supports("set_data_mode"))
        except Exception:
            return False
    return callable(getattr(radio, "set_data_mode", None))


def _power_scale(radio: Any) -> float:
    """Native units per 100 drive points: max watts, else raw 255."""
    unit = getattr(radio, "native_power_unit", "raw_255")
    profile = getattr(radio, "profile", None)
    max_watts_raw = getattr(profile, "max_watts", None)
    max_watts: float | None = None
    if (
        isinstance(max_watts_raw, (int, float))
        and not isinstance(max_watts_raw, bool)
        and max_watts_raw > 0
    ):
        max_watts = float(max_watts_raw)
    watts_native = unit == "watts" or (unit is None and max_watts is not None)
    if watts_native and max_watts is not None:
        return max_watts
    return 255.0


def drive_percent(power_native: Any, radio: Any) -> int:
    """Map a native power level to the 0-100 ``drive`` domain."""
    try:
        native = float(power_native)
    except (TypeError, ValueError):
        return 0
    scale = _power_scale(radio)
    if not scale > 0:
        return 0
    return max(0, min(100, round(native / scale * 100)))


def store_power_to_percent(power_value: Any) -> int:
    """Map a store ``power_level`` (normalized 0..1) to ``drive`` percent.

    The store contract publishes ``power_level`` with ``unit="normalized"``
    (``core/state_pipeline_contracts.py``); native scaling applies only to
    direct radio readbacks (see :func:`drive_percent`).
    """
    try:
        normalized = float(power_value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, round(normalized * 100)))


def mode_profile(radio: Any) -> RadioProfile | None:
    profile = getattr(radio, "profile", None)
    return profile if isinstance(profile, RadioProfile) else None


def _freq_ranges(radio: Any) -> tuple[tuple[int, int], ...]:
    """Profile frequency ranges as (lo, hi); empty when unpublished."""
    profile = getattr(radio, "profile", None)
    ranges = getattr(profile, "freq_ranges", None)
    if not isinstance(ranges, (tuple, list)):
        return ()
    parsed = []
    for entry in ranges:
        try:
            parsed.append((int(entry.start), int(entry.end)))
        except (AttributeError, TypeError, ValueError):
            continue
    return tuple(parsed)


def _project_data(store: StateStore, *, channel_b: bool = False) -> int:
    """Numeric DATA sub-mode of a channel (0 when unpublished)."""
    data_paths = _DATA_B_PATHS if channel_b else _DATA_A_PATHS
    data_value = _store_first(store, data_paths)
    if data_value is None:
        return 0
    try:
        return max(0, int(data_value))
    except (TypeError, ValueError):
        return 0


def tx_role_raw(
    store: StateStore, *, split: bool, profile: RadioProfile | None = None
) -> tuple[str | None, int | None]:
    """Raw TX-role tuple: native mode name and numeric DATA.

    Channel B while split is on, else channel A, through the same
    capability-correct candidate paths the display projection uses. Either
    element is None when evidence is missing. Profiles with DATA encoded in
    their native mode can supply the DATA state from the mode observation.
    """
    mode_paths = _MODE_B_PATHS if split else _MODE_A_PATHS
    data_paths = _DATA_B_PATHS if split else _DATA_A_PATHS
    mode_name = native_mode_name(None, _store_first(store, mode_paths))
    raw_data = _store_first(store, data_paths)
    data_num: int | None = None
    if raw_data is not None:
        try:
            data_num = max(0, int(raw_data))
        except (TypeError, ValueError):
            data_num = None
    native = native_mode_name(profile, mode_name)
    if profile is not None and native is not None:
        entry = profile.mode_entries.get(native)
        if entry is not None and entry.data_partner is not None:
            data_num = 1
        elif raw_data is None and not (
            profile.supports_command("get_data_mode")
            or profile.supports_command("set_data_mode")
        ):
            data_num = 0
    return (native or mode_name, data_num)


def tx_role_tci(
    store: StateStore, *, split: bool, profile: RadioProfile | None = None
) -> tuple[str | None, int | None]:
    """Project the TX mode without a display fallback for missing evidence."""
    mode, data = tx_role_raw(store, split=split, profile=profile)
    if mode is None or data is None:
        return (None, None)
    name = project_native_modulation(profile, mode, data)
    return (name, data) if name is not None else (None, None)


def authority_keyed(authority: Any) -> bool:
    """Whether the managed authority currently holds TX (any non-RX kind).

    The projection reads the intent KIND, not the intent's truthiness: the
    real idle composition carries an RX intent object, which is truthy.
    Doubles without a real intent kind keep the legacy truthiness read.
    """
    if authority is None:
        return False
    try:
        snapshot = authority.snapshot_nowait()
    except Exception:
        return False
    intent = getattr(getattr(snapshot, "state", None), "intent", None)
    kind = getattr(intent, "kind", None)
    if kind is None:
        return bool(intent)
    try:
        from ..runtime.managed_tx_state import ManagedTxIntentKind

        return kind is not ManagedTxIntentKind.RX
    except Exception:
        return bool(intent)


def modulation_target(
    radio: Any, name: str, *, current: object = None
) -> tuple[str, bool] | None:
    """Return the native mode and whether a separate DATA write is needed."""
    entry = TCI_TO_CORE_MODE.get(name)
    if entry is None or not callable(getattr(radio, "set_mode", None)):
        return None
    mode, data = entry
    profile = mode_profile(radio)
    if profile is not None and not profile.supports_command("set_mode"):
        return None
    if profile is None:
        legacy = getattr(getattr(radio, "profile", None), "modes", None)
        if not isinstance(legacy, (tuple, list)) or not legacy:
            legacy = ("AM", "LSB", "USB", "CW", "FM")
        if mode.name in legacy and (not data or supports_data_mode(radio)):
            return mode.name, data
        return None

    preferred = resolve_mode(profile, mode.name, current=current)
    candidates = (preferred, *profile.modes) if preferred else profile.modes
    for native in candidates:
        if project_native_modulation(profile, native, 0) == name:
            return native, False
    if data and supports_data_mode(radio):
        for native in candidates:
            if (
                profile.data_mode_modes is None or native in profile.data_mode_modes
            ) and project_native_modulation(profile, native, 1) == name:
                return native, True
    return None


def announced_modulations(radio: Any) -> tuple[str, ...]:
    """Advertise the same modes that the modulation write can resolve."""
    return tuple(
        name for name in CANONICAL_TCI_MODE_ORDER if modulation_target(radio, name)
    )


def _project_modulation(
    profile: RadioProfile | None,
    store: StateStore,
    fallback: str,
    *,
    channel_b: bool = False,
) -> str:
    mode, data = tx_role_raw(store, split=channel_b, profile=profile)
    return project_native_modulation(profile, mode, data or 0) or fallback


async def project_state(
    radio: Any,
    store: StateStore,
    *,
    managed_keyed: bool = False,
    fallback_modulation: str = "USB",
) -> AdapterState:
    """Project the notifier state: store first, radio second, default last."""
    freq_a = _store_first(store, _FREQ_A_PATHS)
    if freq_a is None:
        get_freq = getattr(radio, "get_freq", None)
        if callable(get_freq):
            try:
                freq_a = int(await get_freq())
            except Exception:
                freq_a = 0
        else:
            freq_a = 0
    try:
        freq_a = int(freq_a)
    except (TypeError, ValueError):
        freq_a = 0

    freq_b = _store_first(store, _FREQ_B_PATHS)
    relative_b = None
    if freq_b is None:
        read_relative = getattr(radio, "read_relative_vfo", None)
        if callable(read_relative):
            try:
                relative_b = await read_relative(selected=False)
                freq_b = int(relative_b.freq_hz)
            except Exception:
                relative_b = None
                freq_b = freq_a
        else:
            freq_b = freq_a
    try:
        freq_b = int(freq_b)
    except (TypeError, ValueError):
        freq_b = freq_a

    profile = mode_profile(radio)
    modulation = _project_modulation(profile, store, fallback_modulation)
    data_a = _project_data(store)
    if relative_b is not None and _store_first(store, _MODE_B_PATHS) is None:
        # No published B mode: complete the tuple from the relative-VFO
        # readback instead of defaulting to A's modulation with DATA zero
        # (single-receiver profiles would otherwise refuse split DIGU keys
        # while accepting plain USB after a B change).
        try:
            stored_b = _store_first(store, _DATA_B_PATHS)
            data_b = stored_b if stored_b is not None else relative_b.data_mode
            try:
                data_b = max(0, int(data_b))
            except (TypeError, ValueError):
                data_b = 0
            modulation_b = (
                project_native_modulation(profile, relative_b.mode, data_b)
                or modulation
            )
        except Exception:
            modulation_b = _project_modulation(
                profile, store, modulation, channel_b=True
            )
            data_b = _project_data(store, channel_b=True)
    else:
        modulation_b = _project_modulation(profile, store, modulation, channel_b=True)
        data_b = _project_data(store, channel_b=True)

    split = _store_value(store, _SPLIT_PATH)
    if split is None:
        get_split = getattr(radio, "get_split", None)
        if callable(get_split) and (
            profile is None or profile.supports_command("get_split")
        ):
            try:
                split = bool(await get_split())
            except Exception:
                split = False
        else:
            split = False
    split = bool(split)

    rit_freq = _store_value(store, _RIT_FREQ_PATH)
    if rit_freq is None:
        get_rit = getattr(radio, "get_rit_frequency", None)
        if callable(get_rit):
            try:
                rit_freq = int(await get_rit())
            except Exception:
                rit_freq = 0
        else:
            rit_freq = 0
    try:
        rit_freq = int(rit_freq)
    except (TypeError, ValueError):
        rit_freq = 0

    rit_on = _store_value(store, _RIT_ON_PATH)
    if rit_on is None:
        get_rit_status = getattr(radio, "get_rit_status", None)
        if callable(get_rit_status):
            try:
                rit_on = bool(await get_rit_status())
            except Exception:
                rit_on = False
        else:
            rit_on = False
    rit_tx = _store_value(store, _RIT_TX_PATH)
    if rit_tx is None:
        get_rit_tx = getattr(radio, "get_rit_tx_status", None)
        if callable(get_rit_tx):
            try:
                rit_tx = bool(await get_rit_tx())
            except Exception:
                rit_tx = False
        else:
            rit_tx = False

    power = _store_first(store, (_POWER_PATH,))
    if power is None:
        get_power = getattr(radio, "get_rf_power", None)
        if callable(get_power):
            try:
                drive = drive_percent(int(await get_power()), radio)
            except Exception:
                drive = 0
        else:
            drive = 0
    else:
        # The store publishes normalized 0..1; native scaling is only for
        # the direct radio readback above.
        drive = store_power_to_percent(power)

    try:
        observed = project_observed_ptt(store.snapshot())
    except Exception:
        observed = ObservedPtt.UNKNOWN
    ptt = observed is ObservedPtt.ON or (
        observed is ObservedPtt.UNKNOWN and managed_keyed
    )

    return AdapterState(
        freq_a=freq_a,
        freq_b=freq_b,
        modulation=modulation,
        data_a=data_a,
        modulation_b=modulation_b,
        data_b=data_b,
        split=bool(split),
        rit_freq=rit_freq,
        rit_on=bool(rit_on),
        rit_tx=bool(rit_tx),
        drive=int(drive),
        ptt=ptt,
    )


def tx_frequency(state: AdapterState) -> int:
    """Effective TX frequency: B when split is on, else A, plus XIT (5.5)."""
    base = state.freq_b if state.split else state.freq_a
    if state.rit_tx:
        base += state.rit_freq
    return base


def _bool(value: bool) -> str:
    return "true" if value else "false"


def _cache_key(line: str) -> str:
    """Stable notification key: command plus selectors, never the value.

    The key drops the last comma segment (the value) so a return to a
    previous value is a key hit with a different line and is re-emitted.
    ``tx_frequency`` carries no selector commas and keys on the whole head.
    """
    head = line.split(";")[0]
    if "," in head:
        return head.rsplit(",", 1)[0]
    return head


#: State lines that always travel together (spec 5.5: all three re-sent).
_DDS_IF_KEYS = ("dds:0", "if:0,0", "if:0,1")


class TciNotifier:
    """Init burst plus delta-to-notification mapping, shared per server."""

    def __init__(
        self,
        *,
        radio: Any,
        store: StateStore,
        managed_present: bool,
        managed_tx_authority: Any = None,
    ) -> None:
        self._radio = radio
        self._store = store
        self._managed_present = managed_present
        self._authority = managed_tx_authority
        self._baseline = store.snapshot()
        self._modulation = "USB"
        self._last_sent: dict[str, str] = {}

    @property
    def managed_present(self) -> bool:
        """Whether the managed TX composition backs this server (spec 7.2)."""
        return self._managed_present

    @property
    def modulation(self) -> str:
        """Last announced TCI modulation (unmapped modes keep it, 5.6)."""
        return self._modulation

    def note_modulation(self, modulation: str) -> None:
        """Retain the last announced modulation through the shared path."""
        if modulation:
            self._modulation = modulation

    def identity_lines(self) -> list[str]:
        """Init-burst identity block, without side effects (spec 5.4)."""
        model = getattr(self._radio, "model", None)
        device = str(model) if isinstance(model, str) and model else "unknown"
        ranges = _freq_ranges(self._radio)
        lines = [
            f"protocol:{TCI_PROTOCOL_NAME},{TCI_PROTOCOL_VERSION};",
            f"device:{device};",
            f"receive_only:{_bool(not self._managed_present)};",
            f"trx_count:{TCI_TRX_COUNT};",
            f"channels_count:{TCI_CHANNELS_COUNT};",
        ]
        if ranges:
            lo = min(start for start, _end in ranges)
            hi = max(end for _start, end in ranges)
            lines.append(f"vfo_limits:{lo},{hi};")
        names = announced_modulations(self._radio)
        lines.append(f"modulations_list:{','.join(names)};")
        return lines

    def _state_lines(self, state: AdapterState) -> list[str]:
        tx = tx_frequency(state)
        return [
            f"dds:0,{state.freq_a};",
            "if:0,0,0;",
            f"if:0,1,{state.freq_b - state.freq_a};",
            f"vfo:0,0,{state.freq_a};",
            f"vfo:0,1,{state.freq_b};",
            f"modulation:0,{state.modulation};",
            f"trx:0,{_bool(state.ptt)};",
            "tune:0,false;",
            f"drive:0,{state.drive};",
            f"tune_drive:0,{state.drive};",
            f"rit_enable:0,{_bool(state.rit_on)};",
            f"xit_enable:0,{_bool(state.rit_tx)};",
            f"split_enable:0,{_bool(state.split)};",
            f"rit_offset:0,{state.rit_freq};",
            f"xit_offset:0,{state.rit_freq};",
            f"tx_enable:0,{_bool(self._managed_present)};",
            f"tx_frequency:{tx};",
        ]

    async def _current_state(
        self, *, managed_keyed: bool | None = None
    ) -> AdapterState:
        if managed_keyed is None:
            managed_keyed = authority_keyed(self._authority)
        state = await project_state(
            self._radio,
            self._store,
            managed_keyed=managed_keyed,
            fallback_modulation=self._modulation,
        )
        self._modulation = state.modulation
        return state

    async def current_lines(self) -> list[str]:
        """Identity plus state lines, without touching the baseline."""
        state = await self._current_state()
        return self.identity_lines() + self._state_lines(state)

    async def init_burst(self) -> list[str]:
        """Render the init burst (spec 5.4) and seed the notification baseline."""
        lines = await self.current_lines() + ["ready;"]
        self._last_sent = {_cache_key(line): line for line in lines}
        self._baseline = self._store.snapshot()
        return lines

    async def refresh(self) -> list[str]:
        """Map the store delta since the last baseline to new lines.

        Lines already sent are suppressed: only changed state reaches the
        broadcast. A store that dropped its history re-emits the full state.
        """
        try:
            delta: SnapshotDelta = self._store.delta_since(self._baseline)
        except Exception:
            delta = self._store.delta_since(StateStore.empty())
        self._baseline = self._store.snapshot()
        watched = set(READ_PATHS)
        if not delta.requires_full_snapshot and not any(
            change.path in watched for change in delta.changes
        ):
            return []
        state = await self._current_state()
        fresh = {_cache_key(line): line for line in self._state_lines(state)}
        changed = {
            key for key, line in fresh.items() if self._last_sent.get(key) != line
        }
        if changed & set(_DDS_IF_KEYS):
            # The DDS/IF triple always travels together (spec 5.5).
            changed |= set(_DDS_IF_KEYS)
        emitted = [fresh[key] for key in fresh if key in changed]
        self._last_sent.update(fresh)
        return emitted

    def data_mode_count(self) -> int:
        """Profile DATA sub-mode count for the mode/DATA glue (spec 5.7)."""
        return int(profile_data_mode_count(self._radio))
