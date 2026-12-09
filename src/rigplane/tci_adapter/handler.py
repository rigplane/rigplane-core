"""TCI adapter handler: the Core side of the leaf ``TciHandler`` (MOR-3821).

One instance per accepted socket; the owner id (``tci-client-N``) is minted
once by the server factory, as ``rigctld-client-N`` is. Reads project the
shared store; writes build a ``CommandIntent`` (``source="tci"``) and take
the same queue and executor arms as a ``rigctld`` write. A write is always
answered: success echoes to every session, a no-op or failure answers the
actual state to the requester only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..audio.route import (
    apply_wsjtx_data_mod_input,
    profile_data_mode_count,
    resolve_audio_route,
    rigctld_wsjtx_policy,
)
from ..core.command_service import (
    CommandExecutionInvalidatedError,
    CommandExecutionResult,
    command_intent_from_request,
    resolve_power_level_target,
)
from ..core.exceptions import CommandError, CommandRejectedError
from ..core.radio_protocol import (
    RelativeVfoFrequencyWritable,
    RelativeVfoModeWritable,
    RelativeVfoReadbackCapable,
    RelativeVfoState,
    RitXitCapable,
    SplitCapable,
    write_mode,
)
from ..core.state_store import StateStore
from ..profiles.mode_resolution import (
    fallback_mode_family,
    native_mode_name,
    relative_mode,
)
from ..runtime.controller_authority import ControllerError
from ..runtime.managed_tx_authority import ATTEMPT_TIMEOUT_S, RETRY_DELAY_S
from ..runtime.managed_tx_submission import (
    ManagedPttTracker,
    execute_managed_ptt,
    release_managed_session_tx,
)
from ..tci.handler import CommandOutcome
from ..tci.protocol import parse_bool, parse_int
from .commands import (
    SPOT_COMMANDS,
    START_STOP_COMMANDS,
    TCI_TO_CORE_MODE,
    TIER_AB_COMMANDS,
)
from .notifier import (
    READ_PATHS,
    TciNotifier,
    authority_keyed,
    drive_percent,
    mode_profile,
    modulation_target,
    project_native_modulation,
    project_state,
    supports_data_mode,
    tx_frequency,
    tx_role_raw,
    tx_role_tci,
)

logger = logging.getLogger(__name__)

__all__ = [
    "SESSION_TX_HANDBACK_TIMEOUT_S",
    "TciAdapterConfig",
    "TciAdapterHandler",
]

#: Bound on each wait for a departing session's managed-TX handback: one
#: authority attempt plus its retry delay, the same sum ``rigctld`` uses
#: (``SESSION_TX_HANDBACK_TIMEOUT_S`` there; recomputed from the shared
#: authority constants because the adapter may not import the sibling seat).
SESSION_TX_HANDBACK_TIMEOUT_S: float = ATTEMPT_TIMEOUT_S + RETRY_DELAY_S

#: Commands whose first argument is the ``trx`` index (always 0, spec 5.3).
_TRX_SCOPED = frozenset(
    {
        "vfo",
        "modulation",
        "split_enable",
        "trx",
        "drive",
        "tune",
        "tune_drive",
        "rit_enable",
        "xit_enable",
        "rit_offset",
        "xit_offset",
        "dds",
        "if",
        "tx_enable",
        "tx_frequency",
    }
)


class TciAdapterConfig:
    """Adapter knobs (mirrors the rigctld seat's timeout/cache pair)."""

    def __init__(self, *, command_timeout: float = 2.0, cache_ttl: float = 0.2) -> None:
        self.command_timeout = command_timeout
        self.cache_ttl = cache_ttl


class _TciWriteError(Exception):
    """A TCI write that could not be completed."""


class _TciCommandExecutor:
    """Execute TCI write intents against the radio (rigctld parity).

    The ticket is captured at the start of every intent and re-validated
    immediately before each radio effect; when another seat holds the
    controller the write is refused with no radio effect. Relative-VFO
    writes carry the validation as ``before_set`` so the transport's
    final currency check enforces it as well.
    """

    def __init__(self, handler: TciAdapterHandler) -> None:
        self._handler = handler

    async def execute(self, intent: Any) -> CommandExecutionResult:
        handler = self._handler
        try:
            ticket = handler._capture_ticket()
        except ControllerError as exc:
            raise CommandRejectedError(str(exc)) from exc
        name = intent.name
        params = intent.params
        if name == "set_freq":
            handler._validate_ticket(ticket)
            await handler._radio.set_freq(
                int(params["freq_hz"]), receiver=int(params.get("receiver", 0))
            )
        elif name == "set_split_freq":
            handler._validate_ticket(ticket)
            await handler._queued_split_freq(intent, ticket)
        elif name == "set_mode":
            receiver = int(params.get("receiver", 0))
            mode = str(params["mode"])
            handler._validate_ticket(ticket)
            await write_mode(handler._radio, mode, receiver=receiver)
        elif name == "set_split":
            handler._validate_ticket(ticket)
            await handler._radio.set_split(bool(params["on"]))
        elif name == "set_rit":
            handler._validate_ticket(ticket)
            await handler._radio.set_rit_frequency(int(params["hz"]))
        elif name == "set_xit":
            handler._validate_ticket(ticket)
            await handler._radio.set_rit_frequency(int(params["hz"]))
        elif name == "set_rit_status":
            handler._validate_ticket(ticket)
            await handler._radio.set_rit_status(bool(params["on"]))
        elif name == "set_rit_tx_status":
            handler._validate_ticket(ticket)
            await handler._radio.set_rit_tx_status(bool(params["on"]))
        elif name == "set_rf_power":
            handler._validate_ticket(ticket)
            await handler._radio.set_rf_power(int(params["native"]))
        elif name == "set_key_speed":
            handler._validate_ticket(ticket)
            await handler._radio.set_key_speed(int(params["speed"]))
        else:
            raise ValueError(f"unsupported TCI command intent: {name!r}")
        return CommandExecutionResult()


class TciAdapterHandler:
    """Per-connection TCI command handler (reads, writes, teardown)."""

    def __init__(
        self,
        *,
        radio: Any,
        state_store: StateStore,
        owner: str,
        managed_tx_authority: Any = None,
        command_queue: Any = None,
        command_service: Any = None,
        controller_authority: Any = None,
        state_model_service: Any = None,
        config: TciAdapterConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        supplied = (
            managed_tx_authority is not None,
            command_queue is not None,
            command_service is not None,
        )
        if any(supplied) and not all(supplied):
            raise ValueError(
                "managed authority, command queue, and service must be supplied together"
            )
        if not owner:
            raise ValueError("owner must be a non-empty session id")
        if state_model_service is None:
            # The web seat attaches the service to the radio during start,
            # after listeners are built: handlers are minted per connection,
            # so read the radio-carried service here (the rigctld seat does
            # the same through its capability protocol). Duck-typed: the
            # freshness call below re-validates the shape before using it.
            state_model_service = getattr(radio, "state_model_service", None)
        self._radio = radio
        self._store = state_store
        self._owner = owner
        self._authority = managed_tx_authority
        self._queue = command_queue
        self._service = command_service
        self._controller_authority = controller_authority
        self._state_model_service = state_model_service
        self._tracker = ManagedPttTracker()
        # Last adapter-programmed TX tuple (native mode, DATA, MOD
        # input): the key-down check (spec 5.7) requires the readback to
        # match it. Set on every modulation write and split enable.
        self._tx_required: tuple[str, int | bool, int | None] | None = None
        self._tx_tuple_uncertain = False
        self._config = config or TciAdapterConfig()
        self._clock = clock
        self._notifier = TciNotifier(
            radio=radio,
            store=state_store,
            managed_present=all(supplied),
            managed_tx_authority=managed_tx_authority,
        )
        self._executor = _TciCommandExecutor(self)
        self._ignored_logged: set[str] = set()
        self._state_model_service_checked = False

    @property
    def owner(self) -> str:
        """The lease-bearing owner id minted for this socket."""
        return self._owner

    @property
    def notifier(self) -> TciNotifier:
        """The shared projection object (C2 writes re-project through it)."""
        return self._notifier

    # -- leaf contract ---------------------------------------------------

    async def on_connect(self) -> Sequence[str]:
        """Register the session, then return the init burst (spec 5.4)."""
        if self._queue is not None:
            self._queue.register_session(self._owner)
        return await self._notifier.init_burst()

    async def on_binary(self, payload: bytes) -> None:
        """Binary frames are phase audio: ignored until it ships (spec 6.2)."""

    async def on_disconnect(self) -> None:
        """Unregister the session, then release its managed TX lease (7.4).

        Unregistration runs before the awaited disconnect cleanup so no
        queued key can outlive the socket; the managed release is preserved
        on every path.
        """
        try:
            if self._queue is not None:
                self._queue.unregister_session(self._owner)
        finally:
            await release_managed_session_tx(
                self.release_session_tx if self._authority is not None else None,
                self._owner,
                handback_timeout_s=SESSION_TX_HANDBACK_TIMEOUT_S,
            )

    async def release_session_tx(self, session_id: str) -> None:
        """Hand back any managed TX lease ``session_id`` still holds."""
        try:
            if self._authority is not None:
                await self._authority.owner_disconnect(session_id)
        except Exception:
            logger.warning(
                "tci: managed TX release for session %s failed",
                session_id,
                exc_info=True,
            )

    async def on_command(self, name: str, args: tuple[str, ...]) -> CommandOutcome:
        """Handle one parsed command; never raises into the server."""
        try:
            return await self._dispatch(name, args)
        except Exception:
            logger.debug("tci %s: command %s failed", self._owner, name, exc_info=True)
            return CommandOutcome()

    # -- dispatch --------------------------------------------------------

    async def _dispatch(self, name: str, args: tuple[str, ...]) -> CommandOutcome:
        if name not in TIER_AB_COMMANDS:
            # Tier C or unknown (spec 6.1): ignored without a reply, logged
            # once per connection with the name only (C0 needs the names).
            if name not in self._ignored_logged:
                self._ignored_logged.add(name)
                logger.info(
                    "tci %s: ignoring Tier C/unknown command %s", self._owner, name
                )
            return CommandOutcome()
        if name in _TRX_SCOPED and not self._trx_ok(args):
            return CommandOutcome()
        if name in START_STOP_COMMANDS:
            echo = f"{name};"
            return CommandOutcome(to_sender=(echo,), to_others=(echo,))
        if name in SPOT_COMMANDS:
            # Accepted and dropped: no panorama exists (spec 5.5).
            return CommandOutcome()
        if name == "ready":
            return CommandOutcome()
        if name == "vfo":
            if len(args) >= 3:
                return await self._write_vfo(args)
            return await self._read_vfo(args)
        if name == "modulation":
            if len(args) >= 2:
                return await self._write_modulation(args)
            return await self._read_modulation()
        if name == "split_enable":
            if len(args) >= 2:
                return await self._write_split(args)
            return await self._read_split()
        if name == "trx":
            if len(args) >= 2:
                return await self._write_trx(args)
            return await self._read_trx()
        if name in ("drive", "tune_drive"):
            if name == "drive" and len(args) >= 2:
                return await self._write_drive(args)
            if len(args) >= 2:
                # ``tune_drive`` sets are ignored (spec 6.4).
                return await self._sender_current(self._read_drive(name))
            return await self._read_drive(name)
        if name == "tune":
            # Not honoured (spec 6.4): always "not tuning", to the requester.
            return CommandOutcome(to_sender=("tune:0,false;",))
        if name in ("rit_enable", "xit_enable"):
            if len(args) >= 2:
                return await self._write_rit_enable(name, args)
            return await self._read_rit_enable(name)
        if name in ("rit_offset", "xit_offset"):
            if len(args) >= 2:
                return await self._write_rit_offset(name, args)
            return await self._read_rit_offset(name)
        if name == "tx_enable":
            # Server only (spec 5.5): a client set is answered with current.
            if len(args) >= 2:
                return await self._sender_current(self._read_tx_enable())
            return await self._read_tx_enable()
        if name == "tx_frequency":
            if len(args) >= 2:
                return await self._sender_current(self._read_tx_frequency())
            return await self._read_tx_frequency()
        if name in ("dds", "if"):
            return await self._read_dds_if()
        if name in ("cw_keyer_speed", "cw_macros_speed"):
            if len(args) >= 1:
                return await self._write_key_speed(name, args)
            return await self._read_key_speed(name)
        if name in (
            "vfo_limits",
            "modulations_list",
            "trx_count",
            "channels_count",
            "device",
            "protocol",
            "receive_only",
        ):
            return await self._read_identity(name)
        return CommandOutcome()

    @staticmethod
    def _trx_ok(args: tuple[str, ...]) -> bool:
        """The trx selector, when present, must address receiver 0 (5.3)."""
        if not args:
            return True
        try:
            return int(args[0]) == 0
        except ValueError:
            return False

    # -- reads -----------------------------------------------------------

    def _ensure_fresh(self, reason: str) -> None:
        """Ask acquisition to refresh, the way the rigctld seat does.

        The state-model contract is synchronous (enqueue and return), so a
        coroutine ``ensure_fresh`` is skipped, never awaited; the caller
        always re-projects the store afterwards.
        """
        service = self._state_model_service
        if service is None or self._config.cache_ttl <= 0:
            return
        ensure = getattr(service, "ensure_fresh", None)
        if ensure is None or not callable(ensure):
            return
        import inspect

        if inspect.iscoroutinefunction(ensure):
            return
        try:
            ensure(
                READ_PATHS,
                max_age=self._config.cache_ttl,
                priority="user",
                reason=reason,
            )
        except Exception:
            logger.debug("tci %s: ensure_fresh failed", self._owner, exc_info=True)

    async def _state(self) -> Any:
        self._ensure_fresh("tci.read")
        state = await project_state(
            self._radio,
            self._store,
            managed_keyed=authority_keyed(self._authority),
            fallback_modulation=self._notifier.modulation,
        )
        # Reads share the projection path: retain what was announced so a
        # later unmapped mode falls back to it (never to a stale value).
        self._notifier.note_modulation(state.modulation)
        return state

    def _capture_ticket(self) -> Any:
        """Capture the controller ticket for one write (rigctld parity).

        Raises :class:`ControllerError` when the seat is held elsewhere:
        the caller refuses the write with the actual state and performs
        no radio effect. The explicit remote-mode check mirrors the key
        path, so doubles without a ``capture`` method are gated exactly
        like the real authority (whose ``capture`` refuses there too).
        """
        controller = self._controller_authority
        if controller is None:
            return None
        if getattr(controller, "mode", "local") == "remote":
            raise ControllerError("controller holds the remote seat")
        capture = getattr(controller, "capture", None)
        if not callable(capture):
            return None
        return capture()

    @staticmethod
    def _validate_ticket(ticket: Any) -> None:
        """Re-validate a captured ticket immediately before the effect."""
        if ticket is not None:
            ticket.authority.validate(ticket)

    async def _execute_write(self, intent: Any) -> None:
        """Run one write intent through the shared command pipeline.

        With the composed service present every intent goes through
        :meth:`CommandService.execute` with the adapter executor (pending
        overlays, lifecycle, invalidation — exactly like the rigctld
        seat); in seat-less tests the same executor runs directly, so the
        controller gate holds on every path.
        """
        service = self._service
        execute = getattr(service, "execute", None)
        if callable(execute):
            try:
                await execute(intent, executor=self._executor)
            except CommandExecutionInvalidatedError as exc:
                raise _TciWriteError(f"write invalidated: {exc}") from exc
            return
        await self._executor.execute(intent)

    @staticmethod
    def _reply(line: str) -> CommandOutcome:
        return CommandOutcome(to_sender=(line,), to_others=(line,))

    async def _read_vfo(self, args: tuple[str, ...]) -> CommandOutcome:
        channel = 0
        if len(args) >= 2:
            try:
                channel = int(args[1])
            except ValueError:
                channel = 0
            if channel not in (0, 1):
                return CommandOutcome()
        state = await self._state()
        freq = state.freq_a if channel == 0 else state.freq_b
        return self._reply(f"vfo:0,{channel},{freq};")

    async def _read_modulation(self) -> CommandOutcome:
        state = await self._state()
        return self._reply(f"modulation:0,{state.modulation};")

    async def _read_split(self) -> CommandOutcome:
        state = await self._state()
        return self._reply(f"split_enable:0,{_tf(state.split)};")

    async def _read_trx(self) -> CommandOutcome:
        state = await self._state()
        return self._reply(f"trx:0,{_tf(state.ptt)};")

    async def _read_drive(self, name: str = "drive") -> CommandOutcome:
        state = await self._state()
        return self._reply(f"{name}:0,{state.drive};")

    async def _read_rit_enable(self, name: str) -> CommandOutcome:
        state = await self._state()
        on = state.rit_on if name == "rit_enable" else state.rit_tx
        key = "rit_enable" if name == "rit_enable" else "xit_enable"
        return self._reply(f"{key}:0,{_tf(on)};")

    async def _read_rit_offset(self, name: str) -> CommandOutcome:
        state = await self._state()
        key = "rit_offset" if name == "rit_offset" else "xit_offset"
        return self._reply(f"{key}:0,{state.rit_freq};")

    async def _read_tx_enable(self) -> CommandOutcome:
        return self._reply(f"tx_enable:0,{_tf(self._notifier.managed_present)};")

    async def _read_tx_frequency(self) -> CommandOutcome:
        state = await self._state()
        # No trx prefix: eesdr-tci declares TX_FREQUENCY without rx/sub_rx.
        return self._reply(f"tx_frequency:{tx_frequency(state)};")

    async def _read_dds_if(self) -> CommandOutcome:
        state = await self._state()
        lines = (
            f"dds:0,{state.freq_a};",
            "if:0,0,0;",
            f"if:0,1,{state.freq_b - state.freq_a};",
        )
        return CommandOutcome(to_sender=lines, to_others=lines)

    async def _read_key_speed(self, name: str) -> CommandOutcome:
        speed = 20
        get_speed = getattr(self._radio, "get_key_speed", None)
        if callable(get_speed):
            try:
                speed = int(await get_speed())
            except Exception:
                pass
        return self._reply(f"{name}:{speed};")

    async def _read_identity(self, name: str) -> CommandOutcome:
        lines = await self._notifier.current_lines()
        picked = tuple(sorted({line for line in lines if line.startswith(f"{name}:")}))
        if not picked:
            return CommandOutcome()
        return CommandOutcome(to_sender=picked, to_others=picked)

    # -- writes ----------------------------------------------------------

    async def _sender_current(self, read: Any) -> CommandOutcome:
        """Answer the actual state to the requester only (no-op/failure)."""
        outcome = await read
        return CommandOutcome(to_sender=outcome.to_sender)

    def _refuse_key(self) -> CommandOutcome:
        """Refuse a key: ``trx:0,false;`` to the requester only (spec 5.5).

        A refused PTT is never broadcast: other clients keep their own
        state, and the notifier (not the refusal) reports real changes.
        """
        return CommandOutcome(to_sender=("trx:0,false;",))

    async def _write_trx(self, args: tuple[str, ...]) -> CommandOutcome:
        """Key or unkey through the shared managed ingress (spec 7.3)."""
        want = parse_bool(args[1])
        if want is None:
            # Unparsable set degrades to a read (spec 6.1 rule 2).
            return await self._sender_current(self._read_trx())
        if not want:
            return await self._unkey()
        return await self._key(args[2] if len(args) >= 3 else None)

    async def _key(self, source: str | None) -> CommandOutcome:
        """Key the current input via the managed authority (spec 7.3)."""
        if source is not None:
            # Audio phase absent: any explicit source (incl. ``tci``) is
            # refused. Accepting it would key whatever input the data
            # route selected, which is not what the client asked for.
            logger.info(
                "tci %s: refusing key with explicit source %s",
                self._owner,
                source,
            )
            return self._refuse_key()
        if self._authority is None or self._queue is None or self._service is None:
            # No managed composition: legacy ``set_ptt`` fallback does
            # not exist for TCI (spec 7.2).
            return self._refuse_key()
        controller = self._controller_authority
        if controller is not None and getattr(controller, "mode", "local") == "remote":
            return self._refuse_key()
        try:
            if self._authority.held_by_other(self._owner):
                return self._refuse_key()
            if self._authority.radio_tx_refusal_nowait() is not None:
                return self._refuse_key()
        except Exception:
            logger.debug(
                "tci %s: TX admission probe failed", self._owner, exc_info=True
            )
            return self._refuse_key()
        loop = asyncio.get_running_loop()
        try:
            # The tuple check runs INSIDE the managed admission (as
            # ``before_on``): after the intent commits to PTT(owner) and
            # before PTT_ON dispatches. A mode/DATA change queued between
            # an early look and admission is therefore refused with no
            # PTT write, instead of keying a stale tuple.
            submission, ready = self._tracker.begin_key(
                self._authority,
                owner=self._owner,
                on=True,
                expires_at_monotonic=loop.time() + self._config.command_timeout,
                connection_generation=self._queue.capture_connection_generation(),
                before_on=self._check_tx_tuple,
            )
            await execute_managed_ptt(
                authority=self._authority,
                queue=self._queue,
                owner=self._owner,
                on=True,
                submission=submission,
                ready=ready,
                source="tci",
                provider_generation=self._store.provider_generation,
            )
        except Exception:
            # Rejected, failed setup, radio refusal, timeout: all are
            # ``trx:0,false;`` to the requester (spec 7.3 step 3). Only an
            # external cancellation propagates (never swallowed: it is a
            # ``BaseException``, and the disconnect path releases the
            # lease explicitly).
            logger.debug("tci %s: managed key failed", self._owner, exc_info=True)
            return self._refuse_key()
        return self._reply("trx:0,true;")

    async def _unkey(self) -> CommandOutcome:
        """Release our lease, if any; always answered (spec 7.3)."""
        if self._authority is None or self._queue is None:
            return await self._sender_current(self._read_trx())
        loop = asyncio.get_running_loop()
        try:
            # Only a key-down captures the connection generation: an
            # unkey never touches the queue's ordering gate, so teardown
            # keeps working after the consumer unbinds (MOR-3821).
            submission, ready = self._tracker.begin_key(
                self._authority,
                owner=self._owner,
                on=False,
                expires_at_monotonic=loop.time() + self._config.command_timeout,
                connection_generation=None,
            )
            await execute_managed_ptt(
                authority=self._authority,
                queue=self._queue,
                owner=self._owner,
                on=False,
                submission=submission,
                ready=ready,
                source="tci",
                provider_generation=self._store.provider_generation,
            )
        except Exception:
            logger.debug("tci %s: managed unkey failed", self._owner, exc_info=True)
            return await self._sender_current(self._read_trx())
        return self._reply("trx:0,false;")

    async def _check_tx_tuple(self) -> bool:
        """Admission-time check (spec 5.7): observed TX tuple matches.

        Runs inside the managed admission (as ``before_on``), on a fresh
        read-back of the RAW TX-role tuple (native mode, numeric DATA,
        MOD input). Missing evidence, a changed tuple or MOD input, or a
        failed readback refuses the key with no PTT write. With no prior
        programming (bare ``trx:0,true``) the current input keys when the
        radio is correctly configured and the authority admits it: there
        is no per-socket programming prerequisite.
        """
        if self._tx_tuple_uncertain:
            return False
        required = self._tx_required
        if required is None:
            return True
        mode, data, mod_input = required
        try:
            state = await self._state()
            profile = mode_profile(self._radio)
            actual_name, actual_data = tx_role_raw(
                self._store, split=state.split, profile=profile
            )
        except Exception:
            logger.debug("tci %s: TX tuple readback failed", self._owner, exc_info=True)
            return False
        if actual_name != mode or actual_data != data:
            return False
        if (
            isinstance(data, int)
            and not isinstance(data, bool)
            and data > 0
            and mod_input is not None
        ):
            getter = getattr(self._radio, f"get_data{int(data)}_mod_input", None)
            if not callable(getter):
                return False
            try:
                actual_input = await getter()
            except Exception:
                return False
            try:
                if int(actual_input) != int(mod_input):
                    return False
            except (TypeError, ValueError):
                return False
        return True

    def _intent(self, name: str, params: Mapping[str, Any], **kwargs: Any) -> Any:
        """Build the ``source="tci"`` intent (validation + normalization)."""
        return command_intent_from_request(
            name,
            dict(params),
            source="tci",
            command_id=f"tci-{name}-{time.monotonic_ns()}",
            session_id=self._owner,
            timeout=self._config.command_timeout,
            **kwargs,
        )

    async def _write_vfo(self, args: tuple[str, ...]) -> CommandOutcome:
        try:
            channel = int(args[1])
        except ValueError:
            return await self._sender_current(self._read_vfo(args))
        hz = parse_int(args[2])
        if channel not in (0, 1) or hz is None or hz <= 0:
            return await self._sender_current(self._read_vfo(args[:2]))
        if channel == 0:
            try:
                intent = self._intent("set_freq", {"freq": hz, "receiver": 0})
                await self._execute_write(intent)
            except Exception:
                logger.debug("tci %s: set_freq failed", self._owner, exc_info=True)
                return await self._sender_current(self._read_vfo(args[:2]))
            return self._reply(f"vfo:0,0,{hz};")
        try:
            intent = self._intent("set_split_freq", {"freq_hz": hz})
            await self._execute_write(intent)
        except Exception:
            logger.debug("tci %s: set_split_freq failed", self._owner, exc_info=True)
            return await self._sender_current(self._read_vfo(args[:2]))
        return self._reply(f"vfo:0,1,{hz};")

    async def _queued_split_freq(self, intent: Any, ticket: Any) -> None:
        """Channel-1 write: queued when managed, direct otherwise (rigctld)."""
        if self._authority is not None and self._queue is not None:
            loop = asyncio.get_running_loop()
            completion: asyncio.Future[None] = loop.create_future()
            timeout = self._config.command_timeout
            try:
                self._queue.put_ordered(
                    intent,
                    future=completion,
                    command_id=intent.id,
                    source=intent.source,
                    session_id=self._owner,
                    expires_at_monotonic=loop.time() + timeout,
                    provider_generation=self._store.provider_generation,
                    connection_generation=(self._queue.capture_connection_generation()),
                )
                await asyncio.wait_for(completion, timeout=timeout)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise _TciWriteError("split write timed out") from exc
            except (CommandRejectedError, ControllerError, CommandError) as exc:
                raise _TciWriteError(f"split write refused: {exc}") from exc
            finally:
                if not completion.done():
                    completion.cancel()
                await asyncio.gather(completion, return_exceptions=True)
            return
        if not isinstance(self._radio, RelativeVfoFrequencyWritable):
            raise _TciWriteError("no relative-VFO surface")
        try:
            await self._radio.write_relative_vfo_frequency(
                int(intent.params["freq_hz"]),
                selected=False,
                before_set=lambda: self._validate_ticket(ticket),
            )
        except (CommandRejectedError, ControllerError, CommandError) as exc:
            raise _TciWriteError(f"split write refused: {exc}") from exc

    async def _write_modulation(self, args: tuple[str, ...]) -> CommandOutcome:
        name = args[1].strip().upper()
        restored_modulation = None
        try:
            modulation = TCI_TO_CORE_MODE.get(name)
            if modulation is None:
                raise _TciWriteError("unsupported TCI modulation")
            ticket = self._capture_ticket()
            profile = mode_profile(self._radio)
            current, _ = tx_role_raw(self._store, split=False)
            read_mode = getattr(self._radio, "get_mode", None)
            if len(fallback_mode_family(profile, name)) > 1 and callable(read_mode):
                current, _ = await read_mode()
            target = modulation_target(self._radio, name, current=current)
            if target is None:
                raise _TciWriteError("modulation is unavailable on the active profile")
            native, set_data = target
            if isinstance(self._radio, SplitCapable) and (
                profile is None or profile.supports_command("get_split")
            ):
                read_split = getattr(self._radio, "read_split", None)
                split = await (
                    read_split() if callable(read_split) else self._radio.get_split()
                )
            else:
                split = (await self._state()).split
            original_a = original_b = None
            if split:
                if not self._can_sync_split_mode() or not isinstance(
                    self._radio, RelativeVfoReadbackCapable
                ):
                    raise _TciWriteError("cannot synchronize the split TX mode")
                original_a = await self._radio.read_relative_vfo(selected=True)
                original_b = await self._radio.read_relative_vfo(selected=False)
            _, data_on = modulation
            policy_data, policy_input = rigctld_wsjtx_policy(
                resolve_audio_route(self._radio)
            )
            count = profile_data_mode_count(self._radio)
            data_value = (
                policy_data
                if set_data and type(policy_data) is int and 0 < policy_data <= count
                else data_on
            )
            self._validate_ticket(ticket)
            intent = self._intent("set_mode", {"mode": native, "receiver": 0})
            was_uncertain = self._tx_tuple_uncertain
            if original_a is not None:
                self._tx_tuple_uncertain = True
            split_write_started = False
            try:
                await self._execute_write(intent)
                self._tx_tuple_uncertain = True
                if set_data:
                    await self._write_data_on(data_value, ticket)
                elif not data_on:
                    await self._write_data_off(
                        ticket, if_active=native not in ("USB", "LSB")
                    )
                split_write_started = True
                await self._sync_split_mode(native, data_value, ticket)
                if set_data:
                    self._validate_ticket(ticket)
                    await apply_wsjtx_data_mod_input(
                        self._radio, data_mode=data_value, source=policy_input
                    )
            except (Exception, asyncio.CancelledError):
                if original_a is not None:
                    restored = await self._restore_split_modes(
                        original_a, original_b if split_write_started else None, ticket
                    )
                    if restored:
                        self._tx_tuple_uncertain = was_uncertain
                        restored_modulation = project_native_modulation(
                            profile, original_a.mode, original_a.data_mode
                        )
                raise
            self._tx_required = (native, data_value, policy_input)
            self._tx_tuple_uncertain = False
            self._notifier.note_modulation(name)
        except Exception as exc:
            logger.warning(
                "tci %s: modulation %r refused: %s",
                self._owner,
                name,
                str(exc) or type(exc).__name__,
            )
            # The TCI spec has no error frame. Section 5.5 returns actual state.
            if restored_modulation is not None:
                self._notifier.note_modulation(restored_modulation)
                return CommandOutcome(
                    to_sender=(f"modulation:0,{restored_modulation};",)
                )
            return await self._sender_current(self._read_modulation())
        return self._reply(f"modulation:0,{name};")

    async def _write_data_on(self, value: int | bool, ticket: Any) -> None:
        """Write a separate DATA flag or numbered sub-mode."""
        if not supports_data_mode(self._radio):
            raise _TciWriteError("no DATA-mode command")
        setter = getattr(self._radio, "set_data_mode", None)
        if not callable(setter):
            raise _TciWriteError("no DATA-mode command")
        self._validate_ticket(ticket)
        await setter(value)

    async def _write_data_off(self, ticket: Any = None, *, if_active: bool) -> None:
        """Clear DATA for a plain USB/LSB set, verified like rigctld's."""
        if not supports_data_mode(self._radio):
            return
        setter = getattr(self._radio, "set_data_mode", None)
        if not callable(setter):
            return
        reader = getattr(self._radio, "get_data_mode", None)
        if if_active and callable(reader) and not await reader():
            return
        self._validate_ticket(ticket)
        await setter(False)
        if callable(reader) and await reader():
            raise _TciWriteError("DATA still on after clear")

    def _can_sync_split_mode(self) -> bool:
        if not isinstance(self._radio, RelativeVfoModeWritable):
            return False
        supports = getattr(self._radio, "supports_command", None)
        return not callable(supports) or supports("write_relative_vfo_mode")

    async def _restore_split_modes(
        self, a: RelativeVfoState, b: RelativeVfoState | None, ticket: Any
    ) -> bool:
        profile = mode_profile(self._radio)
        restored = True
        if b is not None:
            try:
                await self._sync_split_mode(
                    b.mode,
                    b.data_mode,
                    ticket,
                    filter_width=b.filter_num,
                )
            except Exception:
                restored = False
                logger.exception("tci %s: could not restore split TX mode", self._owner)
        try:
            native = native_mode_name(profile, a.mode) or a.mode
            partner = None
            if profile is not None and a.data_mode:
                partner = next(
                    (
                        name
                        for name, entry in profile.mode_entries.items()
                        if entry.data_partner == native
                    ),
                    None,
                )
            self._validate_ticket(ticket)
            await write_mode(self._radio, partner or native, filter_width=a.filter_num)
            if partner is None and supports_data_mode(self._radio):
                if a.data_mode:
                    await self._write_data_on(a.data_mode, ticket)
                else:
                    await self._write_data_off(ticket, if_active=True)
            observed = await self._radio.read_relative_vfo(selected=True)
            if (observed.mode, observed.data_mode) != (a.mode, a.data_mode):
                raise _TciWriteError("restored split RX mode did not match readback")
        except Exception:
            logger.exception("tci %s: could not restore split RX mode", self._owner)
            return False
        return restored

    async def _sync_split_mode(
        self,
        native: str,
        data: int | bool,
        ticket: Any,
        *,
        filter_width: int | None = None,
    ) -> None:
        """Keep B's mode tuple equal to A's (spec 5.7).

        Direct radio call, never queued: the ``set_split_mode`` intent
        binding rejects numeric DATA (``ValueError: data must be a boolean
        or None``), so the queued intent cannot carry the sub-mode P0e
        added. The method itself is that widened surface. The controller
        ticket travels as ``before_set`` so the transport's final currency
        check enforces it too.
        """
        if not self._can_sync_split_mode():
            return
        mode = relative_mode(mode_profile(self._radio), native)
        await self._radio.write_relative_vfo_mode(
            mode.value if mode is not None else native,
            selected=False,
            data=data if data > 1 else bool(data),
            filter_width=filter_width,
            before_set=lambda: self._validate_ticket(ticket),
        )

    async def _write_split(self, args: tuple[str, ...]) -> CommandOutcome:
        on = parse_bool(args[1])
        if on is None:
            return await self._sender_current(self._read_split())
        if not isinstance(self._radio, SplitCapable):
            return await self._sender_current(self._read_split())
        try:
            if on:
                ticket = self._capture_ticket()
                await self._sync_split_on(ticket)
            intent = self._intent("set_split", {"on": on})
            await self._execute_write(intent)
        except Exception as exc:
            logger.warning(
                "tci %s: split_enable %s refused: %s",
                self._owner,
                on,
                str(exc) or type(exc).__name__,
            )
            return await self._sender_current(self._read_split())
        return self._reply(f"split_enable:0,{_tf(on)};")

    async def _sync_split_on(self, ticket: Any) -> None:
        """On ``split_enable:0,true``, program B with A's tuple (spec 5.7)."""
        if not self._can_sync_split_mode():
            raise _TciWriteError("cannot synchronize the split TX mode")
        profile = mode_profile(self._radio)
        native, data = tx_role_raw(self._store, split=False, profile=profile)
        if native is None or data is None:
            raise _TciWriteError("RX mode or DATA state is unavailable")
        if tx_role_tci(self._store, split=False, profile=profile)[0] is None:
            raise _TciWriteError(f"RX mode {native!r} has no TCI modulation")
        _, split_input = rigctld_wsjtx_policy(resolve_audio_route(self._radio))
        await self._sync_split_mode(native, data, ticket)
        self._tx_required = (native, data, split_input)

    async def _write_rit_enable(
        self, name: str, args: tuple[str, ...]
    ) -> CommandOutcome:
        on = parse_bool(args[1])
        if on is None:
            return await self._sender_current(self._read_rit_enable(name))
        key = "rit_enable" if name == "rit_enable" else "xit_enable"
        if not isinstance(self._radio, RitXitCapable):
            return await self._sender_current(self._read_rit_enable(name))
        try:
            if name == "rit_enable":
                intent = self._intent("set_rit_status", {"on": on})
            else:
                intent = self._intent("set_rit_tx_status", {"on": on})
            await self._execute_write(intent)
        except Exception:
            logger.debug("tci %s: rit status failed", self._owner, exc_info=True)
            return await self._sender_current(self._read_rit_enable(name))
        return self._reply(f"{key}:0,{_tf(on)};")

    async def _write_rit_offset(
        self, name: str, args: tuple[str, ...]
    ) -> CommandOutcome:
        hz = parse_int(args[1])
        if hz is None:
            return await self._sender_current(self._read_rit_offset(name))
        key = "rit_offset" if name == "rit_offset" else "xit_offset"
        if not isinstance(self._radio, RitXitCapable):
            return await self._sender_current(self._read_rit_offset(name))
        try:
            # Offset writes change ONLY the offset (spec 5.5): TCI exposes
            # separate enable commands, so no enable state is touched here.
            if name == "rit_offset":
                intent = self._intent("set_rit", {"hz": hz})
            else:
                intent = self._intent("set_xit", {"hz": hz})
            await self._execute_write(intent)
        except Exception:
            logger.debug("tci %s: rit offset failed", self._owner, exc_info=True)
            return await self._sender_current(self._read_rit_offset(name))
        return self._reply(f"{key}:0,{hz};")

    async def _write_drive(self, args: tuple[str, ...]) -> CommandOutcome:
        pct = parse_int(args[1])
        if pct is None or not 0 <= pct <= 100:
            # Out-of-domain input degrades to a read (spec 6.1 rule 2).
            return await self._sender_current(self._read_drive("drive"))
        setter = getattr(self._radio, "set_rf_power", None)
        if not callable(setter):
            return await self._sender_current(self._read_drive("drive"))
        try:
            radio_profile = getattr(self._radio, "profile", None)
            native, _normalized = resolve_power_level_target(
                pct / 100.0,
                power_native_unit=getattr(self._radio, "native_power_unit", "raw_255"),
                power_max_watts=getattr(radio_profile, "max_watts", None),
                power_min_watts=getattr(radio_profile, "min_watts", None),
                power_write_quantum=getattr(radio_profile, "power_write_quantum", None),
            )
            intent = self._intent(
                "set_rf_power",
                {"value": pct / 100.0, "native": int(native)},
                power_native_unit=getattr(self._radio, "native_power_unit", "raw_255"),
                power_max_watts=getattr(radio_profile, "max_watts", None),
                power_min_watts=getattr(radio_profile, "min_watts", None),
                power_write_quantum=getattr(radio_profile, "power_write_quantum", None),
            )
            await self._execute_write(intent)
        except Exception:
            logger.debug("tci %s: set_rf_power failed", self._owner, exc_info=True)
            return await self._sender_current(self._read_drive("drive"))
        actual = drive_percent(int(native), self._radio)
        return self._reply(f"drive:0,{actual};")

    async def _write_key_speed(
        self, name: str, args: tuple[str, ...]
    ) -> CommandOutcome:
        speed = parse_int(args[0])
        if speed is None or speed <= 0:
            return await self._sender_current(self._read_key_speed(name))
        setter = getattr(self._radio, "set_key_speed", None)
        if not callable(setter):
            return await self._sender_current(self._read_key_speed(name))
        try:
            intent = self._intent("set_key_speed", {"speed": speed})
            await self._execute_write(intent)
        except Exception:
            logger.debug("tci %s: set_key_speed failed", self._owner, exc_info=True)
            return await self._sender_current(self._read_key_speed(name))
        return self._reply(f"{name}:{speed};")


def _tf(value: bool) -> str:
    return "true" if value else "false"
