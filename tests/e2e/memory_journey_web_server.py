"""Memory Store/Clear WebServer targets for the memory seam Chromium tests (MOR-3644).

Simulated radios only — this fake never touches hardware. MemoryJourneyRadio
stands in for the real Icom backend's memory surface
(``src/rigplane/runtime/radio.py``: ``IcomRadio.set_memory_mode`` /
``memory_write`` / ``memory_to_vfo`` / ``memory_clear`` /
``read_memory_entries`` — CI-V 0x08 select, 0x09 write-VFO-to-memory, 0x0A
memory-to-VFO, the profile-declared clear (0x0B or 1A 00 + address + FF) and
the 1A 00 channel read). It models those verbs as an in-memory channel store
keyed by ``(group, channel)`` behind the real WebServer, so the Playwright
seam tests cross browser UI click -> panel-commands -> WebSocket -> server
handler -> backend dispatch -> simulator, and read memory contents back
through ``GET /api/v1/memories`` or a ``memory_to_vfo`` recall.

``--model`` picks the rig profile the fake resolves:

- ``IC-7610`` (default): channel-addressed memory with a verified
  ``[memory].write_layout`` and no ``memory_read`` capability. The layout
  keeps the legacy ``0b_channel`` clear form, so the server withholds the
  ``memory_clear`` tag (MOR-6388) and the new window offers Store on the
  number grid with Clear disabled ("Not available on this radio yet").
  The single-channel read decodes from that write record (MOR-6205), so
  the server answers ``count=1`` and the Store read-back applies. The
  fake still admits ``set_memory_mode`` / ``memory_write`` /
  ``memory_clear`` in ``supports_command`` (MOR-6205).
- ``IC-7300``: channel-addressed memory with a verified
  ``[memory].write_layout`` declaring the documented ``1a00_ff`` clear
  form and no ``memory_read`` capability — the server publishes both the
  ``memory_write`` and ``memory_clear`` tags, so the new window offers
  Store/Clear on the number grid with the clear dialog enabled
  (MOR-6388: the number-grid clear-dialog coverage lives on this model,
  since the IC-7610's legacy form leaves Clear disabled).
- ``IC-705``: group+channel-addressed memory with a verified write layout AND
  ``memory_read`` — read-back goes through ``GET /api/v1/memories``; a Clear
  without an explicit group is refused by the server (the window always sends
  the chosen group). The fake admits the same three verbs, so both tags are
  published and the table offers Store/Clear. A Store names its slot in the
  ``memory_write`` parameters (the select and the write are one server
  operation); a grouped address on its own still recalls.
- ``FTX-1``: a ``[memory]`` section with NO ``write_layout`` — Clear is
  refused ``memory_write_unverified`` before anything is enqueued, and the
  fake admits no memory verb in ``supports_command`` — no tag is published
  and the window offers no Store/Clear button.
- ``IC-905``: NO ``[memory]`` section at all — the window gets the number
  grid with Store only (``memory_write`` needs no write layout, but
  ``memory_clear`` does, so no Clear tag and no Clear button), and every
  single-channel read answers 404 "no memory listing" (MOR-6205: the Store
  read-back keeps the "sent" verdict).

Seeding (all repeatable, ``GROUP:CHANNEL`` addresses group 0 on the
channel-addressed fakes):

- ``--seed 0:5=14074000,USB`` pre-stores a channel, so a spec can open the
  window on a stored slot without sending anything first.
- ``--unreadable 0:7`` reports the slot but undecodable (MOR-6209): the
  listing carries it with ``status: "unreadable"``, never as empty or free.
- ``--spoil 0:6`` stores 1 kHz above the VFO on writes to that slot, so the
  read-back after a Store mismatches what was sent.
- ``--refuse-select 0:6`` refuses the select of a Store naming that slot,
  so the write never follows it (MOR-6205: the frontend tests that path).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rigplane.core.radio_protocol import TuningSource
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.types import MemoryEntry
from rigplane.exceptions import CommandError, CommandRejectedError
from rigplane.web.server import WebConfig, WebServer

ROOT = Path(__file__).resolve().parents[2]
# Non-shipping simulator helpers live at the repository root (as in pytest).
sys.path.insert(0, str(ROOT))
# SerialMockRadio and the journey fake are non-shipping test doubles that
# live under tests/.
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "e2e"))
from journey_web_server import JourneyRadio  # noqa: E402
from serial_stub import _MockObservationPoller  # noqa: E402

MODELS = ("IC-7610", "IC-7300", "IC-705", "FTX-1", "IC-905")


class MemoryJourneyRadio(JourneyRadio):
    """JourneyRadio plus a simulated MemoryCapable / MemoryReadCapable store.

    The memory channel contents live in ``_channels`` — the fake's analogue
    of the radio's own memory bank. ``memory_write`` selects the slot its
    parameters name (a ``--refuse-select`` slot refuses, like a NAKed
    select) and copies the active VFO slot into it (the CI-V 0x09
    semantics: the "radio" builds its own record, which is why this verb
    needs no host-side write layout); ``memory_to_vfo`` copies a stored
    channel back, and a cleared or
    never-stored channel recalls as a no-op, exactly like a radio with an
    empty slot. ``set_memory_contents``/``set_bsr`` exist only to satisfy the
    MemoryCapable protocol shape; the seam tests never call them.

    ``unreadable`` slots are reported but undecodable (``MemoryEntry`` with
    ``unreadable=True``); ``spoil`` slots store 1 kHz above the VFO, so the
    read-back after a Store mismatches what was sent (MOR-6205).
    """

    #: The verbs the tags need (``web/runtime_helpers.py:
    #: projected_memory_write_tags``) on a radio with a channel write — the
    #: old window's Store/Clear path. The FTX-1 admits none of them.
    _MEMORY_WRITE_COMMANDS = frozenset(
        {"set_memory_mode", "memory_write", "memory_clear"}
    )

    #: How far above the VFO a ``--spoil`` write stores (Hz).
    SPOIL_OFFSET_HZ = 1000

    def __init__(
        self,
        *,
        model: str = "IC-7610",
        seed: Sequence[tuple[int, int, int, str]] = (),
        unreadable: Sequence[tuple[int, int]] = (),
        spoil: Sequence[tuple[int, int]] = (),
        refuse_select: Sequence[tuple[int, int]] = (),
    ) -> None:
        super().__init__(model=model)
        self._channels: dict[tuple[int, int], tuple[int, str]] = {}
        for group, channel, freq, mode in seed:
            self._channels[(group, channel)] = (freq, mode)
        self._unreadable: set[tuple[int, int]] = set(unreadable)
        self._spoil: set[tuple[int, int]] = set(spoil)
        self._refuse_select: set[tuple[int, int]] = set(refuse_select)
        self._selected_memory: tuple[int, int] = (0, 1)
        self._tuning_source = TuningSource.VFO

    def supports_command(self, command: str, *, receiver: int | None = None) -> bool:
        if command == "select_tuning_source":
            return True
        # MOR-6205: the tags the new window's Store/Clear follow — admitted
        # only where the radio has a channel write. Nothing else changes:
        # every other verb keeps the answer the seam tests always saw.
        if self._profile.model == "FTX-1":
            return False
        return command in self._MEMORY_WRITE_COMMANDS

    async def set_memory_mode(self, channel: int, group: int | None = None) -> None:
        if isinstance(channel, TuningSource):
            self._tuning_source = channel
            return
        self._selected_memory = (0 if group is None else group, channel)
        if group is None:
            return  # the select-only form selects a slot for Store
        # The recall form (MOR-4219): the radio goes to the Memory mode on
        # the channel, so its operating frequency and mode become the stored
        # channel's; an empty channel changes nothing here.
        self._tuning_source = TuningSource.MEMORY
        stored = self._channels.get(self._selected_memory)
        if stored is not None:
            freq, mode = stored
            await self.set_freq(freq)
            await self.set_mode(mode)

    def _select_slot(self, group: int, channel: int) -> None:
        """Name the slot a Store writes into, refusing refused slots.

        The fake analogue of the real backend's select frames (the group
        frame where the addressing has one, the channel frame, never the
        bare select): selecting a ``--refuse-select`` slot raises, so the
        frontend can test a refused select, and no write follows it.
        """
        if (group, channel) in self._refuse_select:
            raise CommandError(f"the radio refused the select {group}/{channel}")
        self._selected_memory = (group, channel)

    async def memory_write(
        self, channel: int | None = None, group: int | None = None
    ) -> None:
        if channel is not None:
            self._select_slot(0 if group is None else group, channel)
        if self._tuning_source is TuningSource.MEMORY:
            stored = self._channels.get(self._selected_memory)
            if stored is None:
                raise CommandRejectedError("the selected memory is empty")
            # Selecting the occupied channel changed the source of the write.
            # Store writes its existing contents back.
            freq, mode = stored
            await self.set_freq(freq)
            await self.set_mode(mode)
            return
        slot = self._slots[0][self._vfo_slot[0]]
        if self._selected_memory in self._spoil:
            self._channels[self._selected_memory] = (
                slot.freq + self.SPOIL_OFFSET_HZ,
                slot.mode.name,
            )
            return
        self._channels[self._selected_memory] = (slot.freq, slot.mode.name)

    async def memory_to_vfo(self, channel: int) -> None:
        stored = self._channels.get((self._selected_memory[0], channel))
        if stored is None:
            return
        freq, mode = stored
        await self.set_freq(freq)
        await self.set_mode(mode)

    async def memory_clear(self, channel: int, group: int | None = None) -> None:
        slot = (0 if group is None else group, channel)
        self._channels.pop(slot, None)
        # A cleared slot reads back empty — never still undecodable.
        self._unreadable.discard(slot)

    async def set_memory_contents(self, mem: Any) -> None:
        raise CommandError("set_memory_contents is not modelled by this simulator")

    async def set_bsr(self, bsr: Any) -> None:
        raise CommandError("set_bsr is not modelled by this simulator")

    async def read_memory_entries(
        self, group: int, channels: Sequence[int]
    ) -> list[MemoryEntry]:
        entries: list[MemoryEntry] = []
        for channel in channels:
            if (group, channel) in self._unreadable:
                entries.append(
                    MemoryEntry(
                        group=group, channel=channel, empty=False, unreadable=True
                    )
                )
                continue
            stored = self._channels.get((group, channel))
            if stored is None:
                entries.append(MemoryEntry(group=group, channel=channel, empty=True))
            else:
                freq, mode = stored
                entries.append(
                    MemoryEntry(
                        group=group,
                        channel=channel,
                        empty=False,
                        frequency_hz=freq,
                        mode=mode,
                    )
                )
        return entries

    def baseline_observations(self) -> tuple[Observation, ...]:
        """Journey baseline plus the VFO-slot identity the Store path needs.

        ``makeMemoryHandlers().onStore`` reads the ACTIVE slot's identity
        (``main.activeSlot``, ``main.vfoA.freqHz``/``mode``), which the plain
        journey baseline never emits — the journey scenarios store nothing.
        Emit the mock's own A/B slot state so the store/clear affordances
        enable exactly as they do against a radio that answers 0x07 0xD2.
        """
        now = time.monotonic()
        meta = SourceMetadata(
            source="state_poller", provider="serial_mock", native_id="baseline"
        )
        observations: list[Observation] = list(super().baseline_observations())
        facts = {
            "tuning_source": self._tuning_source.name.lower(),
            "memory_channel": self._selected_memory[1],
        }
        observations.extend(
            Observation(
                path=FieldPath.global_("vfo", field),
                value=value,
                source=meta,
                timestamp_monotonic=now,
                max_age=None,
            )
            for field, value in facts.items()
        )
        for receiver in sorted(self._rx):
            rid = str(receiver)
            observations.append(
                Observation(
                    path=FieldPath.active_slot(rid),
                    value=self._vfo_slot[receiver],
                    source=meta,
                    timestamp_monotonic=now,
                    max_age=None,
                )
            )
            for slot_name in ("A", "B"):
                slot = self._slots[receiver][slot_name]
                for name, value in (
                    ("freq_hz", slot.freq),
                    ("mode", slot.mode.name),
                    ("filter_num", slot.filter_width),
                    ("data_mode", slot.data_mode),
                ):
                    observations.append(
                        Observation(
                            path=FieldPath.vfo_slot(rid, slot_name, "freq_mode", name),
                            value=value,
                            source=meta,
                            timestamp_monotonic=now,
                            max_age=None,
                        )
                    )
        return tuple(observations)

    def create_observation_poller(
        self,
        *,
        callback: Any,
        command_queue: Any = None,
    ) -> "_MemoryObservationPoller":
        return _MemoryObservationPoller(
            self, callback=callback, command_queue=command_queue
        )


class _MemoryObservationPoller(_MockObservationPoller):
    """The mock observation poller plus the memory command family.

    Everything else still falls through to the shared drain; the memory verbs
    the web control handler enqueues (SetMemoryMode / MemoryWrite /
    MemoryToVfo / MemoryClear) would otherwise be silently ignored by the
    plain mock's ``case _`` arm.
    """

    async def _execute_command(self, cmd: Any) -> None:
        from rigplane._poller_types import (
            MemoryClear,
            MemoryToVfo,
            MemoryWrite,
            SetMemoryMode,
        )

        radio = self._radio
        match cmd:
            case SetMemoryMode(channel=channel, group=group):
                await radio.set_memory_mode(channel, group=group)
            case MemoryWrite(channel=channel, group=group):
                await radio.memory_write(channel, group)
            case MemoryToVfo(channel=channel):
                await radio.memory_to_vfo(channel)
            case MemoryClear(channel=channel, group=group):
                await radio.memory_clear(channel, group=group)
            case _:
                await super()._execute_command(cmd)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=18771, type=int)
    parser.add_argument("--static-dir", default=ROOT / "frontend" / "dist", type=Path)
    parser.add_argument(
        "--model",
        default="IC-7610",
        choices=MODELS,
        help="rig profile the simulated radio resolves (default: IC-7610)",
    )
    parser.add_argument(
        "--freq",
        default=None,
        type=int,
        help="set the radio's MAIN frequency in Hz before serving (default: baseline)",
    )
    parser.add_argument(
        "--seed",
        action="append",
        default=[],
        metavar="GROUP:CHANNEL=FREQ_HZ,MODE",
        help="pre-store a channel, e.g. --seed 0:5=14074000,USB (repeatable)",
    )
    parser.add_argument(
        "--unreadable",
        action="append",
        default=[],
        metavar="GROUP:CHANNEL",
        help="report the slot but undecodable, e.g. --unreadable 0:7 (repeatable)",
    )
    parser.add_argument(
        "--spoil",
        action="append",
        default=[],
        metavar="GROUP:CHANNEL",
        help="writes to the slot store 1 kHz above the VFO, so the read-back "
        "after a Store mismatches (repeatable)",
    )
    parser.add_argument(
        "--refuse-select",
        action="append",
        default=[],
        metavar="GROUP:CHANNEL",
        help="a Store naming the slot refuses the select, so no write "
        "follows it (repeatable)",
    )
    return parser.parse_args()


def _parse_slot(text: str) -> tuple[int, int]:
    """Parse a ``GROUP:CHANNEL`` address (``--unreadable`` / ``--spoil``)."""
    group_text, sep, channel_text = text.partition(":")
    if not sep:
        raise ValueError(f"expected GROUP:CHANNEL, got {text!r}")
    return int(group_text), int(channel_text)


def _parse_seed(text: str) -> tuple[int, int, int, str]:
    """Parse a ``--seed`` value into ``(group, channel, freq_hz, mode)``."""
    addr, sep, value = text.partition("=")
    if not sep:
        raise ValueError(f"expected GROUP:CHANNEL=FREQ_HZ,MODE, got {text!r}")
    freq_text, comma, mode = value.partition(",")
    if not comma or not mode:
        raise ValueError(f"expected GROUP:CHANNEL=FREQ_HZ,MODE, got {text!r}")
    group, channel = _parse_slot(addr)
    return group, channel, int(freq_text), mode


async def run() -> None:
    args = parse_args()
    if not args.static_dir.is_dir():
        raise SystemExit(f"frontend build is missing: {args.static_dir}")
    radio = MemoryJourneyRadio(
        model=args.model,
        seed=[_parse_seed(text) for text in args.seed],
        unreadable=[_parse_slot(text) for text in args.unreadable],
        spoil=[_parse_slot(text) for text in args.spoil],
        refuse_select=[_parse_slot(text) for text in args.refuse_select],
    )
    await radio.connect()
    try:
        if args.freq is not None:
            await radio.set_freq(args.freq)
        server = WebServer(
            radio,
            WebConfig(
                host=args.host,
                port=args.port,
                static_dir=args.static_dir,
                radio_model=radio.model,
                discovery=False,
                read_only=False,
            ),
        )
        await server.serve_forever(
            on_started=lambda: print(
                f"{radio.model} memory journey fake ready at "
                f"http://{args.host}:{args.port}/?ui=v2",
                flush=True,
            )
        )
    finally:
        await radio.disconnect()


if __name__ == "__main__":
    asyncio.run(run())
