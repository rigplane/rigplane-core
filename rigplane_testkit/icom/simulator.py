"""Mock UDP radio server for integration testing.

Emulates an Icom IC-7610 over UDP so that transport/radio/CLI tests can run
without real hardware.  Two asyncio datagram servers are always started:

  * control port  – authentication handshake, pings, token renewal
  * CI-V port     – CI-V command / response exchange

plus, only with ``enable_audio=True``, a third one:

  * audio port    – the LAN audio port the status reply advertises
    (RX stream, TX frame sink; ``simulator_audio.AudioPortMixin``)

Usage::

    server = MockIcomRadio()
    await server.start()
    # ... connect IcomRadio to server.control_port ...
    await server.stop()
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import struct
import time
from collections import deque
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal

from rigplane.core.types import Mode, bcd_decode, bcd_encode
from rigplane.commands import parse_civ_frame
from rigplane.scope import ScopeAssembler
from rigplane_testkit.icom.faults import Direction, FaultPlan, Port
from rigplane_testkit.icom.fixtures import scope_wave_templates
from rigplane_testkit.icom.replay import RecordedAnswerTable, extract_civ_frame
from rigplane_testkit.icom.rx_source import RxSource
from rigplane_testkit.icom.simulator_audio import (
    AudioPortMixin,
    RxAudioFormat,
    TxAudioFormat,
)
from rigplane_testkit.transmit_side import TransmitRule, TransmitSide, VfoRecord

logger = logging.getLogger(__name__)


def _log_packet_diagnostic(direction: str, label: str, packet: bytes) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return
    if label == "civ":
        frame = extract_civ_frame(packet)
        if frame is not None:
            logger.debug("sim packet %s civ frame=%s", direction, frame.hex())
    elif label == "ctrl" and direction == "out" and len(packet) == 0x50:
        logger.debug(
            "sim packet out status civ_port=%d error=0x%08X",
            struct.unpack_from(">H", packet, 0x42)[0],
            struct.unpack_from("<I", packet, 0x30)[0],
        )


# Error codes carried in the status / login response at offset 0x30 (little-endian).
_ERR_OK = 0x00000000
_ERR_AUTH_FAIL = 0xFEFFFFFF  # credential failure (login)
_ERR_PREV_SESSION_ACTIVE = 0xFFFFFFFF  # busy / previous session still held
_ERR_TOKEN_REJECT = 0xFFFFFFFF  # renewal for a token naming no live session

# Token request-type magics carried at pkt[0x15] of a 0x40-byte control packet.
_TOKEN_REMOVE = 0x01  # graceful withdraw — frees the held session immediately
_TOKEN_ACK = 0x02  # initial token acknowledgement
_TOKEN_RENEW = 0x05  # keepalive renewal

# OpenClose magics carried at pkt[0x15] of a 0x16-byte CI-V packet.
_OPENCLOSE_CLOSE = 0x00  # graceful data-port close — frees the held session
_OPENCLOSE_OPEN = 0x04

# Conninfo notice (unsolicited 0x90, radio → client): request-type 0x00 at
# 0x15 marks it radio-originated; the busy u32 at 0x60 = 0 means "session free"
# (recorded IC-7610 layout, bench capture MOR-2625/2627 and recording w2).
_CONNINFO_NOTICE_REQUEST_TYPE = 0x00
# Recorded timing: the notice follows the drop by ~0.1 s (MOR-2625/2627).
_DROP_NOTICE_DELAY_S = 0.1
# Recorded timing (recording w2): after the power-off notice the radio still
# answers discovery and pings for ~0.02 s before going dark.
_POWER_OFF_NOTICE_WINDOW_S = 0.02

# Default keepalive hold: the recorded IC-7610 dead-session hold, 83.4-85.9 s
# (MOR-3391, fresh logins from separate ports; MOR-6272). It was an
# accelerated 0.5 s — one control ping period — so a live, pinging client
# lost its session on ordinary ping jitter and its next 60 s token renewal
# was rejected. Tests that need a fast turnover pass an explicit
# keepalive_hold_s.
_DEFAULT_KEEPALIVE_HOLD_S = 85.0

# Retransmit-request cadence while a CI-V sequence gap is open: a round
# (the request sent twice) follows a client tracked packet only when the
# previous round is at least 0.075 s old, and otherwise the 0.1 s loop
# repeats it for a silent client (recorded IC-7610, never closer than
# 77 ms apart; ``tests/fixtures/ic7610/retransmit_gaps.jsonl``).
_CIV_GAP_RETRANSMIT_PERIOD_S = 0.1
_CIV_GAP_ROUND_MIN_SPACING_S = 0.075

# How long an unclaimed orphan CI-V stream state survives a session's
# unclean end: IC-7610, MOR-3418, between 126 and 150 s, w43/w44.
ORPHAN_CIV_STATE_EXPIRY_S = 140.0

# IC-7610 receive-only w55/w55b: MAIN at mid speed had 543 frames with a
# 0.120 s median gap; SUB at fast speed had 1855 with a 0.0344 s median gap.
# The measured summary is in frozen #4204's tracked scope_cadence.json and
# lane-a-ic7610-bench.md. The reduced main civ_pairs scope window has only
# one MAIN and four SUB waves, so these medians are not derived from it.
_SCOPE_GAP_S = {0x00: 0.0344, 0x01: 0.120}
_SCOPE_TICK_S = 0.005


# The scope-wave recording is the IC-7610's: its rows carry the source
# address 0x98. A LAN personality at another CI-V address (MOR-3907/3910)
# replays the same waves with the source byte retargeted — a declared
# tier-C gap, see docs/internals/sim-serve-contract.md.
_SCOPE_RECORDING_RADIO_ADDR = 0x98


def _retarget_scope_wave(frame: bytes, radio_addr: int) -> bytes:
    """Rewrite a recorded wave's source address byte (index 3) only."""
    return frame[:3] + bytes([radio_addr]) + frame[4:]


def _retarget_scope_span_wave(frame: bytes, span_hz: int) -> bytes:
    """Rewrite a centre-mode 27 00 wave's f2 (span) field (MOR-4436).

    The single header of these single-packet (01/01) templates is
    ``receiver, seq, seqmax, mode, f1(5 BCD), f2(5 BCD), oor`` after
    ``FE FE to from 27 00`` — located through the production
    :func:`rigplane.commands.parse_civ_frame`, then rewritten by
    byte-surgery (there is no production wave-frame builder; the
    templates replay recorded bytes). Only centre-mode (mode 0x00) waves
    are rewritten, to the 5-byte little-endian BCD the recorded IC-7610
    template carries; any other shape passes through unchanged.
    """
    try:
        parsed = parse_civ_frame(frame)
    except ValueError:
        return frame
    if (
        parsed.command != 0x27
        or parsed.sub != 0
        or len(parsed.data) < 15
        or parsed.data[1:3] != b"\x01\x01"
        or parsed.data[3] != 0x00
    ):
        return frame
    return frame[:15] + bcd_encode(span_hz, width=5) + frame[20:]


def _load_scope_templates(
    radio_addr: int, *, dual_receiver: bool = False
) -> dict[int, list[bytes]]:
    """Select recorded scope rows, then validate waves with the shared helper.

    The rows load with the recording's own source address (0x98) and are
    then retargeted to ``radio_addr`` so a client of a personality at
    another address accepts the frames. A single-receiver personality
    keeps MAIN waves only; a dual-receiver one needs MAIN and SUB.
    """
    fixture = (
        Path(__file__).resolve().parents[2] / "tests/fixtures/ic7610/civ_pairs.jsonl"
    )
    rows = [
        row
        for line in fixture.read_text(encoding="utf-8").splitlines()
        if (row := json.loads(line)).get("window") == "scope"
    ]
    loaded = scope_wave_templates(rows, radio_addr=_SCOPE_RECORDING_RADIO_ADDR)
    templates = {
        receiver: [_retarget_scope_wave(frame, radio_addr) for frame in waves]
        for receiver, waves in loaded.items()
        if dual_receiver or receiver == 0x00
    }
    required = {0x00, 0x01} if dual_receiver else {0x00}
    needed = "MAIN and SUB waves" if dual_receiver else "MAIN waves"
    if not required <= templates.keys():
        raise ValueError(f"recorded scope window needs {needed}")
    return templates


def _blank_scope_wave(frame: bytes) -> bytes:
    """Zero wave pixels while preserving metadata parsed by ScopeAssembler."""
    parsed = parse_civ_frame(frame)
    if (
        parsed.command != 0x27
        or parsed.sub != 0
        or parsed.receiver is not None
        or len(parsed.data) < 3
    ):
        return frame
    # Valid BCD sequence bytes preserve ordering; 01 identifies metadata.
    sequence = parsed.data[1]
    sequence_max = parsed.data[2]
    if sequence == 1:
        assembled = ScopeAssembler().feed(parsed.data[1:], parsed.data[0])
        if assembled is None or assembled.out_of_range:
            return frame
        pixel_count = len(assembled.pixels)
    elif 1 < sequence <= sequence_max:
        # Continuations contain receiver + sequence/maximum, then pixels.
        pixel_count = len(parsed.data) - 3
    else:
        return frame
    return frame[: -pixel_count - 1] + bytes(pixel_count) + frame[-1:]


# ---------------------------------------------------------------------------
# Protocol constants (duplicated here to keep mock self-contained)
# ---------------------------------------------------------------------------

_HEADER_SIZE = 0x10  # 16 bytes: len(4) + type(2) + seq(2) + sentid(4) + rcvdid(4)
_PING_SIZE = 0x15  # 21 bytes
_CIV_HEADER_SIZE = 0x15  # 21 bytes before CI-V frame in DATA packets

# Packet type codes
_PT_DATA = 0x00
_PT_CONTROL = 0x01
_PT_ARE_YOU_THERE = 0x03
_PT_I_AM_HERE = 0x04
_PT_DISCONNECT = 0x05
_PT_ARE_YOU_READY = 0x06
_PT_PING = 0x07

# CI-V addresses
_RADIO_DEFAULT_ADDR = 0x98
_CONTROLLER_ADDR = 0xE0

# CI-V command codes
_CIV_PREAMBLE = b"\xfe\xfe"
_CIV_TERM = b"\xfd"
_CMD_FREQ_TRANSCEIVE = 0x00
_CMD_FREQ_GET = 0x03
_CMD_FREQ_SET = 0x05
_CMD_MODE_GET = 0x04
_CMD_MODE_SET = 0x06
_CMD_SPLIT = 0x0F  # split on/off; 0x10-0x12 repeater shift stays unmodelled
_CMD_LEVEL = 0x14
_CMD_METER = 0x15
_CMD_ATT = 0x11
_CMD_PREAMP = 0x16
_CMD_CMD29 = 0x29
_CMD_PTT = 0x1C
_CMD_CTL_MEM_MENU = 0x1A  # 0x1A 0x05 menu items; 0x1A 0x06 DATA mode (0-3)
_CMD_SELECTED_FREQ = 0x25  # Selected/unselected receiver frequency
_CMD_SELECTED_MODE = 0x26  # Selected/unselected receiver mode
_CMD_VFO_SELECT = 0x07  # MAIN/SUB receiver select (D0/D1) and read (D2)
_CMD_ACK = 0xFB
_CMD_NAK = 0xFA
_SUB_RF_POWER = 0x0A
_SUB_SQUELCH = 0x03
_SUB_S_METER = 0x02
_SUB_SWR_METER = 0x12
_SUB_ALC_METER = 0x13
_SUB_PREAMP_STATUS = 0x02
_SUB_DIGISEL_STATUS = 0x4E
_SUB_PTT = 0x00
_SUB_TUNER = 0x01
_SUB_TX_FREQ = 0x03  # read transmit frequency

# CI-V 0x1A 05 menu items modelled by the simulator, as
# ``(item, (default, bcd_bytes))``. The four MOD-input sources (0x0091-
# 0x0094, ``rigs/ic7610.toml`` [commands.overrides]: get/set_data*_mod_input)
# are read at connect by ``src/rigplane/web/radio_poller.py``:
# ``_fetch_mod_inputs``; the two NB items (0x0290/0x0291, ``rigs/ic7610.toml``:
# get/set_nb_depth and get/set_nb_width) by ``_fetch_nb_controls`` on radios
# with the "nb" capability (IC-7610 declares it). MOD-input values follow the
# MOD-input source enum 0=MIC .. 5=LAN (``frontend/src/lib/radio/mod-input.ts``):
# DATA OFF answers ACC (1) and the DATA groups answer LAN (5). NB depth is one
# BCD digit 0-9 and NB width two BCD digits 0-255 — the wire shapes
# ``src/rigplane/commands/levels.py`` set_nb_depth / set_nb_width build — and
# both default to 0 like ``src/rigplane/core/radio_state.py``
# (RadioState.nb_depth / nb_width). All defaults are simulator choices, not
# recorded factory settings. Items outside this table still NAK.
#
# MOR-4660 adds every other profile's DATA-OFF/DATA1 MOD-input rows (the
# per-model sub-addresses in each rig's [commands]). They default to MIC (0) — a
# value every model's enum has, and the state the USB voice warning
# (``src/rigplane/web/mod_input_warning.py``) fires on; a test SETs the
# model's own USB value for the clear case. The enums themselves differ
# per model and live in each profile's [data_mode].inputs.
_CTL_MEM_MENU_STARTUP_ITEMS: dict[bytes, tuple[int, int]] = {
    b"\x00\x91": (1, 1),  # DATA OFF mod input -> ACC
    b"\x00\x92": (5, 1),  # DATA1 mod input -> LAN
    b"\x00\x93": (5, 1),  # DATA2 mod input -> LAN
    b"\x00\x94": (5, 1),  # DATA3 mod input -> LAN
    b"\x02\x90": (0, 1),  # NB depth (0-9, one BCD digit)
    b"\x02\x91": (0, 2),  # NB width (0-255, two BCD digits)
    b"\x00\x66": (0, 1),  # IC-7300 DATA OFF mod input -> MIC
    b"\x00\x67": (0, 1),  # IC-7300 DATA1 mod input -> MIC
    b"\x00\x84": (0, 1),  # IC-7300MK2 DATA OFF mod input -> MIC
    b"\x00\x85": (0, 1),  # IC-7300MK2 DATA1 mod input -> MIC
    b"\x01\x15": (0, 1),  # IC-9700 DATA OFF mod input -> MIC
    b"\x01\x16": (0, 1),  # IC-9700 DATA1 mod input -> MIC
    b"\x01\x18": (0, 1),  # IC-705 DATA OFF mod input -> MIC
    b"\x01\x19": (0, 1),  # IC-705 DATA1 mod input -> MIC
    b"\x01\x26": (0, 1),  # IC-905 DATA OFF mod input -> MIC
    b"\x01\x27": (0, 1),  # IC-905 DATA1 mod input -> MIC
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bcd_byte(value: int) -> int:
    """Encode 0-99 integer to one BCD byte (e.g. 18 → 0x18)."""
    return ((value // 10) << 4) | (value % 10)


def _level_bcd_encode(value: int) -> bytes:
    """Encode 0-9999 level to 2-byte BCD (e.g. 128 → b'\\x01\\x28')."""
    d = f"{value:04d}"
    return bytes([(int(d[0]) << 4) | int(d[1]), (int(d[2]) << 4) | int(d[3])])


def _bcd_decode_value(data: bytes) -> int:
    """Decode packed BCD digits, most significant pair first (120 → b'\\x01\\x20').

    Same layout as ``src/rigplane/commands/_codec.py``: ``_bcd_decode_value``
    (menu/level values), unlike the little-endian-by-byte frequency codec.
    """
    value = 0
    for byte in data:
        value = value * 100 + (byte >> 4) * 10 + (byte & 0x0F)
    return value


def _status_accepted(reply: bytes) -> bool:
    """True when a conninfo status reply claims the session for its client.

    Acceptance is a returned CI-V port with a zero error: the layout
    ``_status_response`` writes (error LE u32 at 0x30, CI-V port BE u16 at
    0x42). Busy rejects and not-ready answers carry port 0.
    """
    if len(reply) < 0x50:
        return False
    error = struct.unpack_from("<I", reply, 0x30)[0]
    civ_port = struct.unpack_from(">H", reply, 0x42)[0]
    return error == _ERR_OK and civ_port != 0


# ---------------------------------------------------------------------------
# asyncio DatagramProtocol
# ---------------------------------------------------------------------------


class _MockProtocol(asyncio.DatagramProtocol):
    """Minimal datagram protocol that routes packets to MockIcomRadio."""

    def __init__(self, owner: "MockIcomRadio", label: str) -> None:
        self._owner = owner
        self._label = label
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            self._owner._on_packet(data, addr, self._label, self)
        except Exception:
            logger.exception("Mock %s: unhandled error", self._label)

    def error_received(self, exc: Exception) -> None:
        logger.debug("Mock %s UDP error: %s", self._label, exc)

    def connection_lost(self, exc: Exception | None) -> None:
        pass

    def send(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._transport is not None and not self._transport.is_closing():
            self._transport.sendto(data, addr)


# ---------------------------------------------------------------------------
# CI-V sequence-gap tracking (recorded IC-7610 behaviour)
# ---------------------------------------------------------------------------


class _CivGapState:
    """Per-session tracking of one CI-V client's tracked sequence numbers.

    ``next_expected`` is None until the first tracked packet, which is
    the OpenClose(open) itself; ``missing`` holds the numbers skipped so
    far and ``held`` the ahead-of-gap packets waiting for the fill, keyed
    by seq as ``(kind, data, addr, sender_id)`` with kind ``"idle"``,
    ``"openclose"`` or ``"data"``.
    The tracker outlives OpenClose(open): a re-sent open never restarts
    it, so a number at or below the last processed one is ignored
    (recorded real IC-7610, MOR-3361). It ends only with the radio
    session — a new accepted login, a conninfo claiming a new session,
    ``drop_session`` or reboot — which clear the whole map.
    """

    def __init__(self, addr: tuple[str, int], sender_id: int) -> None:
        self.addr = addr
        self.sender_id = sender_id
        self.next_expected: int | None = None
        self.missing: set[int] = set()
        self.held: dict[int, tuple[str, bytes, tuple[str, int], int]] = {}
        self.last_round_at: float | None = None
        # True when seeded from the previous session's orphan state
        # (MOR-3418 slice G); only inherited trackers use the w50 knobs.
        self.inherited: bool = False
        # The frontier value inherited at seed; an inherited tracker sends
        # no retransmit requests until one of its packets arrives past it
        # (MOR-3418 fix1, recorded w50 a/b). None for fresh trackers.
        self.inherited_frontier: int | None = None
        # Set once a packet arrives past inherited_frontier; only then do
        # the 0.1 s loop rounds ask for the inherited gap.
        self.inherited_armed: bool = False
        # Fills accepted since the last 0.1 s round (the fill-budget window).
        self.fills_this_round: int = 0
        # Consecutive 0.1 s rounds each missing number went without a fill.
        self.unanswered_rounds: dict[int, int] = {}


def _missing_runs(missing: set[int]) -> list[tuple[int, int]]:
    """Group missing numbers into contiguous ``(first, last)`` runs, sorted."""
    runs: list[tuple[int, int]] = []
    for seq in sorted(missing):
        if runs and seq == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], seq)
        else:
            runs.append((seq, seq))
    return runs


# ---------------------------------------------------------------------------
# MockIcomRadio
# ---------------------------------------------------------------------------


class MockIcomRadio(AudioPortMixin):
    """Asyncio UDP server emulating an IC-7610 for integration testing.

    Handles the full connection lifecycle on two ports, plus the audio
    port when ``enable_audio`` is True:

    * **Control port** – discovery (AYT/IAH), login, token exchange, pings
    * **CI-V port**    – discovery, open/close, CI-V commands, pings
    * **Audio port**   – the LAN audio port the status reply advertises
      (discovery, pings, the recorded RX stream and the client-frame TX
      sink; see :class:`rigplane_testkit.icom.simulator_audio.AudioPortMixin`)

    After calling :meth:`start`, connect an :class:`~rigplane.radio.IcomRadio`
    to ``host:control_port`` and it will go through the full handshake.

    Args:
        host: Bind address for both servers.
        port: Control port hint (0 = OS-assigned).
        civ_port: CI-V port hint (0 = OS-assigned).
        username: Expected username (any value accepted when ``auth_fail`` is False).
        password: Expected password (unused; see ``auth_fail``).
        radio_addr: CI-V address the mock claims to be (default 0x98 = IC-7610).
        lan_civ_echo: Echo every CI-V DATA frame addressed to the radio back
            byte-identical before its reply (recorded IC-7610 LAN behaviour).
            Default True (fidelity); fault-injection tests that mangle the
            reply itself set it False so the plan sees one packet, not two.
        write_confirmation: how the simulated radio confirms a SET:
            ``"ack"`` answers FB (default, unchanged); ``"echo"`` answers
            the SET with its own frame, radio to controller, and no FB.
        fault_plan: optional :class:`~rigplane_testkit.icom.faults.FaultPlan`
            applying per-port/per-direction drop/duplicate/delay/reorder/
            corrupt/truncate rules on top of the legacy ``drop_rate`` /
            ``response_delay`` / ``stall_for`` knobs, which keep working
            unchanged.
        enable_audio: bind the LAN audio-port listener (default False).
            Off, the simulator behaves as before this listener existed:
            the status reply still advertises an audio port but nothing
            listens there and nothing answers. (Named ``enable_audio``
            because ``audio_port`` is already the bound-port property.)
        stateful_ptt: opt-in stateful PTT (default False keeps the
            pre-hook behaviour byte-for-byte: ``1C 00`` GET always answers
            OFF and every ``1C 00`` SET NAKs — the MOR-1217 note). When
            True, SET ``1C 00 01`` / ``1C 00 00`` is acknowledged FB and
            flips the simulated PTT state (readable as :attr:`ptt_on`),
            GET answers the current state, and any other ``1C 00`` payload
            still NAKs.
        ptt_on_session_loss: what the simulated radio does with an active
            PTT when a LAN session ends while the radio stays powered on.
            ``"release"`` unkeys at session end. ``"hold"`` leaves PTT on.
            A power cycle always unkeys. The real IC-7610 session-loss
            behaviour is UNRECORDED (TX is never actuated on the bench), so
            tests that depend on it cover both values
            (``tests/integration/test_tx_under_fault_matrix.py``).
        recorded_answers: optional
            :class:`~rigplane_testkit.icom.replay.RecordedAnswerTable`
            answering requests the native CI-V handlers NAK — including
            requests with no native handler — before the final NAK. A
            native data/ACK answer is kept, and the opt-in
            ``refused_civ_commands`` hook still NAKs first, never overridden
            by the table (answer order in ``_dispatch_civ``). Default None
            changes nothing. The LAN CI-V echo (``lan_civ_echo``) is not
            affected by the table.
        capture_civ_frames: record every well-formed inbound CI-V frame
            addressed to the radio in :attr:`civ_frames_received`.
            Default False (no recording, no retention).
        capture_tx_audio: retain the payload bytes of every recorded
            client audio frame (``audio_tx_frames`` ``payload``, readable
            as PCM via :meth:`audio_tx_pcm` / :meth:`write_tx_wav`).
            Default False keeps payloads unretained (``payload`` is
            ``b""``), so long soaks retain no payload bytes — the
            per-frame metadata list still grows.
        civ_state_survives_unclean_end: keep the CI-V stream state
            (frontier plus gap list) of a session whose hold expires on
            its own as orphan state for the next opener (recorded IC-7610,
            MOR-3418; pinned by
            ``tests/testkit/test_simulator_civ_orphan.py``). Default False
            keeps the previous behaviour. An inherited tracker sends no
            retransmit requests until one of its packets arrives past the
            inherited frontier (recorded w50 a/b). Modelled globally, not
            per IP (unestablished); no expiry of a claimed state is
            modelled (unmeasured).
        orphan_civ_state_expiry_s: how long an unclaimed orphan waits for
            the next opener before it is dropped (default
            ``ORPHAN_CIV_STATE_EXPIRY_S``). A clean logout (owner
            token-remove, disconnect, the stream owner's OpenClose(close))
            and ``reboot`` clear it at once.
        civ_inherited_fills_per_round: fills of missing numbers an
            inherited tracker accepts per 0.1 s round (default 0 =
            unlimited, the #4141 gap model). Extra fills are dropped; the
            loop re-asks and the client resends. From one capture
            (MOR-3418 w50 b: one number per round, in order).
        civ_inherited_drop_unanswered_rounds: consecutive 0.1 s rounds a
            missing number may go without an accepted fill before it is
            dropped from the requested set (default 0 = never, the #4141
            model). From one capture (MOR-3418 w50 b: dropped after
            ~17 rounds).
        clock: monotonic clock the CI-V retransmit-request pacing reads
            (round spacing in :meth:`_civ_gap_gate` and
            :meth:`_civ_gap_send_round`, and the silent-client repeat in
            :meth:`_civ_gap_loop`). Default ``time.monotonic``; tests pass
            a hand-advanced clock to pin the round rate without wall time.
            The repeat loop's own tick timer is the event loop's
            (``asyncio.sleep``), so a test that also lets the loop repeat
            installs the same clock as the loop's ``loop.time``
            (``VirtualClock`` from :mod:`rigplane.testing.timing`); a round
            is due when the clock passes ``last_round_at + spacing``
            (:meth:`_civ_round_due`).
        dual_receiver: opt-in native MAIN/SUB receiver select (default
            False: ``07 D0``/``D1`` fall through to ``recorded_answers`` or
            the final NAK and no selection state is kept; ``07 D2`` still
            reads MAIN). When True, ``07 D0``/``D1`` swap the selected and
            unselected receiver fields (frequency, mode, DATA-mode flag,
            filter) and ``07 D2`` reads the selection (recorded IC-7610
            ``vfo_select`` window). It also selects the scope-wave
            receivers loaded for ``scope_stream``: True loads MAIN and SUB
            (the recorded dual window), False keeps MAIN only and never
            streams SUB, whatever the scope dual-mode byte says.
        absolute_vfo_selectors: give the ``25``/``26`` selector byte the
            absolute meaning (``00`` = VFO A, ``01`` = VFO B) instead of
            selected/unselected, with ``03``/``04`` still reading the
            selected VFO; requires ``vfo_ab``. LIVE G7250 over LAN
            (2026-12-07, MOR-5458/MOR-5463). Default False keeps the Icom
            selected/unselected meaning.
        main_sub_selectors: give the ``25``/``26`` selector byte a fixed
            meaning (``00`` = MAIN, ``01`` = SUB) whichever receiver is
            selected; requires ``dual_receiver`` and excludes
            ``absolute_vfo_selectors``. Documented in the IC-7610 CI-V
            Reference Guide (2021), p.13; the answers with SUB selected are
            not recorded. Default False keeps the selected/unselected meaning.
        transmit_rule: which receiver a key-down uses with Split off and on
            (:class:`~rigplane_testkit.transmit_side.TransmitRule`); requires
            ``stateful_ptt``. Each off-to-on PTT change is then recorded in
            :attr:`key_downs`, and ``1C 03`` answers that receiver's
            frequency. Default None records nothing and leaves ``1C 03`` to
            ``recorded_answers``.
        scope_stream: opt-in replay of recorded ``27 00`` scope waves at
            the measured MAIN/SUB cadence. Off by default. Only complete
            frames from the committed ``scope`` window are emitted.
        scope_blank_waves: emit the recorded ``27 00`` waves with the pixel
            payload zeroed (framing, receiver and sequence bytes intact).
            Models a radio that keeps streaming while it shows another
            screen (front-panel menu, MOR-3690). Requires ``scope_stream``.
        rx_source: optional RX audio source (``rx_source.WavSource``)
            played in place of the byte ramp; None (default) keeps the
            ramp. Restarts from its head on each stream start.
        require_control_discovery: reject login from sender IDs that have
            not sent control discovery, or have since sent DISCONNECT.
        data_capable_modes: set of CI-V mode bytes that can carry the DATA
            flag (None = every mode, the unchanged default). When set, a
            0x26 SET with a non-zero data byte for a mode outside the set
            is NAKed with no state change, and so is a 0x1A 06 DATA-on SET
            while the current mode is outside the set (MOR-4036).
        civ_tx_seq_jump: offset added to the sequence number of the open
            marker — the first numbered CI-V packet of each OpenClose(open)
            — while the radio's own counter advances unchanged, so the
            stream continues from its real numbers right behind it. Models
            a fresh client whose first packet carries a number far ahead of
            the stream that follows: a number from the session that just
            ended (the radio may track numbering per client across
            processes, MOR-3418; owner's IC-705 field log, MOR-4416).
            0 (default) keeps the marker numbered like any other packet.
        substream_discovery: which discovery the CI-V and audio ports
            answer (default ``"i_am_here"`` keeps the recorded IC-7610
            behaviour byte for byte). ``"ping"`` models the Xiegu G7250
            "wfview" network mode (recorded Xiegu G7250 fw V1.0.1,
            MOR-4436): on the CI-V port and on the audio port an AYT is
            answered with one radio-originated ping REQUEST (type 0x07,
            request byte 0x00, sentid = ``radio_id``, rcvdid = the
            client's sender id, per-port sequence, monotonic-ms time
            field) instead of I-Am-Here — one ping per AYT is enough, the
            client repeats AYT. The radio's continuous ~100 ms pinging is
            NOT modelled: no existing loop sends radio-originated pings
            (the 0.1 s ``_civ_gap_loop`` only repeats retransmit requests
            for an open gap). The CI-V port still answers AYR as today;
            the audio port never answers AYR: it starts the RX stream at
            the audio client's first AYT (a later OpenClose(open) from the
            same client retargets, no second stream) and sends the one
            ping REQUEST only after the first RX burst went out, so a
            client always sees data first (recorded G7250 run3, MOR-4436:
            RX data from t=1.055, the first ping at t=1.532). The G7250's
            own sub-stream cadence (pairs of 1388+580 B every 20 ms,
            ~100 pkt/s) is NOT modelled: the stream keeps the recorded
            IC-7610 cadence (three packets every 20 ms). The control port
            is unchanged (AYT→0x04, AYR→0x06). Pinned by
            ``tests/testkit/test_sim_wfview_mode.py``.
        ignored_civ_commands: (cmd, sub) pairs the simulator confirms
            exactly as an applied write would be — FB, or the request
            echo when ``write_confirmation="echo"`` — while running no
            handler, so no state changes (default empty: everything
            dispatches as today). Recorded Xiegu G7250 "wfview" mode
            (MOR-4436): ``05 <freq>`` is confirmed but NOT applied, while
            ``25 00 <freq>`` is applied (the native 0x25 SET already
            updates the frequency). Same ``(cmd, sub|None)`` matching as
            ``refused_civ_commands`` (``(cmd, None)`` matches every frame
            with that command byte); answered after the refusal hook and
            before the native handlers in ``_dispatch_civ``. Stored as a
            set attribute like ``refused_civ_commands``; ``ignored_count``
            counts the confirmations. Pinned by
            ``tests/testkit/test_sim_wfview_mode.py``.
        span_preset_semantics: what the simulator's ``27 15`` span value
            means — the SAME name and values as the profile field
            ``[scope].span_preset_semantics`` of
            ``origin/codex/mor-4385-span-half-width`` (``rigs/_schema.md``:
            ``"half_width"`` = the preset/``27 15`` value is a
            ±half-width, the same value the centre-mode wave carries;
            ``"full_width"`` = the value is the full display width).
            Default None = ``27 15`` is not modelled (today: falls to
            ``recorded_answers`` / NAK, unchanged). When set, the state
            attribute ``scope_span_wire_hz`` (public, tests may set it;
            initial 192_000 = the recorded G7250 reading
            ``27 15 00 | 00 20 19 00 00 00``, MOR-4436) backs the value:
            GET ``27 15 00`` answers ``27 15 00`` + the value in
            ``scope_span_value_bytes`` BCD bytes (little-endian BCD as
            Icom frequency fields — the recorded 6 bytes decode to
            192000); SET ``27 15 00`` + that many BCD bytes updates the
            state and is confirmed (FB, or the echo when
            ``write_confirmation="echo"``); any other length NAKs (a 5-byte
            SET to a 6-byte radio is UNRECORDED); a bare ``27 15`` keeps
            today's fallthrough. With ``scope_stream``, every emitted
            centre-mode wave's f2 field is rewritten to
            ``scope_span_wire_hz // 2`` for ``"full_width"`` and to
            ``scope_span_wire_hz`` for ``"half_width"``; templates are
            otherwise unchanged (the G7250's own single-division 475-point
            shape is not modelled — the production decoder already
            handles it live). Pinned by
            ``tests/testkit/test_sim_wfview_mode.py``.
        scope_span_value_bytes: BCD width of the ``27 15`` value (default
            5, the Icom CI-V width; 6 recorded on the G7250, MOR-4436).
            Must be 5 or 6 (the Icom frequency-field widths
            ``core/types.py`` supports) — anything else raises
            ``ValueError`` in the constructor. Only read when
            ``span_preset_semantics`` is set.
    """

    #: Release reasons that mean the client ended the session itself: the
    #: stream owner's OpenClose(close) (a logout sends it first), the
    #: token-remove, or the control DISCONNECT. A hold expiry is not one.
    CLIENT_END_REASONS = frozenset({"openclose_close", "token_remove", "disconnect"})

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        civ_port: int = 0,
        username: str = "testuser",
        password: str = "testpass",
        radio_addr: int = _RADIO_DEFAULT_ADDR,
        *,
        single_owner: bool = False,
        keepalive_hold_s: float = _DEFAULT_KEEPALIVE_HOLD_S,
        civ_silent_after_open_s: float = 0.0,
        drop_rate: float = 0.0,
        lan_civ_echo: bool = True,
        write_confirmation: Literal["ack", "echo"] = "ack",
        unsolicited_civ: bool = False,
        unsolicited_interval_s: float = 0.1,
        fault_plan: FaultPlan | None = None,
        enable_audio: bool = False,
        stateful_ptt: bool = False,
        ptt_on_session_loss: Literal["hold", "release"] = "hold",
        recorded_answers: RecordedAnswerTable | None = None,
        capture_civ_frames: bool = False,
        capture_tx_audio: bool = False,
        civ_state_survives_unclean_end: bool = False,
        orphan_civ_state_expiry_s: float = ORPHAN_CIV_STATE_EXPIRY_S,
        civ_inherited_fills_per_round: int = 0,
        civ_inherited_drop_unanswered_rounds: int = 0,
        clock: Callable[[], float] | None = None,
        dual_receiver: bool = False,
        vfo_ab: bool = False,
        absolute_vfo_selectors: bool = False,
        main_sub_selectors: bool = False,
        transmit_rule: TransmitRule | None = None,
        scope_stream: bool = False,
        scope_blank_waves: bool = False,
        rx_source: RxSource | None = None,
        require_control_discovery: bool = False,
        data_capable_modes: frozenset[int] | None = None,
        antenna_select: bool = False,
        civ_tx_seq_jump: int = 0,
        open_marker_delay_s: float = 0.0,
        substream_discovery: Literal["i_am_here", "ping"] = "i_am_here",
        ignored_civ_commands: Iterable[tuple[int, int | None]] | None = None,
        span_preset_semantics: Literal["half_width", "full_width"] | None = None,
        scope_span_value_bytes: int = 5,
    ) -> None:
        self._host = host
        self._ctrl_port_hint = port
        self._civ_port_hint = civ_port
        self._username = username
        self._password = password
        self._radio_addr = radio_addr
        self._require_control_discovery = require_control_discovery
        self._discovered_control_ids: set[int] = set()

        # UDP transports (set after start())
        self._ctrl_udp: asyncio.DatagramTransport | None = None
        self._civ_udp: asyncio.DatagramTransport | None = None
        # Protocol objects (set after start()) — the CI-V one is used by the
        # unsolicited loop, the control one by the conninfo notice, so
        # autonomous datagrams go through the same fault-plan funnel as replies.
        self._civ_proto: _MockProtocol | None = None
        self._ctrl_proto: _MockProtocol | None = None

        # Actual bound ports
        self._actual_ctrl_port: int = 0
        self._actual_civ_port: int = 0

        # Connection state (learned during handshake)
        self.radio_id: int = 0xDEADBEEF
        self.token: int = 0x12345678
        self._ctrl_client_id: int = 0
        self._civ_client_id: int = 0
        self._ctrl_seq: int = 1
        self._civ_seq: int = 1
        # Numbering of radio-originated ping REQUESTS on the CI-V port
        # (wfview-mode discovery; the audio port's lives in
        # ``_audio_init``). Starts at 0 like the recorded first ping.
        self._civ_ping_seq = 0

        # Radio state (for CI-V responses)
        # MOR-3064: test-data model-id answered to ``19 00`` (identity read),
        # matching the recorded IC-7610 (answers 19 00 with 98 on LAN and
        # USB) — suites override it per case. ``identity_source`` says where
        # the token comes from: ``"recorded"`` (the IC-7610 default here, or a
        # token from the capability profile) or ``"unverified"`` (a declared
        # personality whose profile has no recorded/documented token; the
        # builder in rigplane_testkit/sim/serve.py sets it, MOR-3907).
        self.model_id: bytes = b"\x98"
        self.identity_source: str = "recorded"
        self._frequency: int = 14_074_000
        self._mode: int = 0x01  # USB
        self._filter: int = 1
        # Split state (0x0F). A simulator choice; the reply shape is the
        # recorded IC-7610's (rx_write_restore window: bare GET answers
        # "0F <state>", SET 00/01 ACKs).
        self._split_on: bool = False
        self._tuner_status: int = 0  # 0=off, 1=on, 2=tuning (0x1C 0x01)
        # Antenna selection (CI-V 0x12, opt-in via antenna_select): 0=ANT1,
        # 1=ANT2, with that connector's RX-ANT byte alongside.
        self._antenna_select = antenna_select
        self._antenna_selected: int = 0
        self._antenna_rx: list[int] = [0, 0]
        self._power: int = 100  # 0-255 level
        self._squelch: int = 0  # 0-255 squelch level, 0 = fully open
        self._s_meter: int = 120  # 0-255
        self._swr: int = 10  # 0-255
        self._alc: int = 0
        self._attenuator: int = 0  # dB (0, 3, 6, ... 45)
        self._preamp: int = 0  # 0=off, 1=PREAMP1, 2=PREAMP2
        self._digisel: int = 0  # 0=off, 1=on

        # Selected/unselected receiver vocabulary (CI-V 0x25/0x26, subcommand
        # 00=selected, 01=unselected). The selected receiver shares the
        # 0x03/0x05/0x04/0x06 state above (plus ``_data_mode`` for the 0x26
        # reply's DATA-mode flag byte); the unselected receiver carries its
        # own fields with the defaults below — a valid fresh-band setup, not
        # a recorded factory state.
        self._data_mode: int = 0  # selected receiver DATA-mode flag: 0=OFF
        self._unselected_frequency: int = 7_074_000  # Hz
        self._unselected_mode: int = 0x01  # USB
        self._unselected_data_mode: int = 0  # 0=OFF
        self._unselected_filter: int = 1  # FIL1
        # Native receiver select (opt-in via dual_receiver): 0 = MAIN is
        # the selected receiver, 1 = SUB is (recorded vfo_select window).
        self._dual_receiver: bool = dual_receiver
        self._selected_receiver: int = 0
        # VFO A/B letter of the selected receiver (CI-V 0x07 00/01). A radio
        # powers up on VFO A; selecting the idle letter swaps the
        # selected/unselected pair, selecting the current one is idempotent.
        self._vfo_ab = vfo_ab
        self._selected_vfo_letter: str = "A"
        if absolute_vfo_selectors and not vfo_ab:
            raise ValueError("absolute_vfo_selectors requires vfo_ab")
        self._absolute_vfo_selectors = absolute_vfo_selectors
        if main_sub_selectors and (not dual_receiver or absolute_vfo_selectors):
            raise ValueError(
                "main_sub_selectors requires dual_receiver and excludes "
                "absolute_vfo_selectors"
            )
        self._main_sub_selectors = main_sub_selectors
        # MOR-4036: the set of CI-V mode bytes that can carry the DATA flag
        # (None = every mode, today's behaviour — unchanged for all existing
        # tests). When set, a 0x26 SET whose data byte is non-zero for a mode
        # outside the set is NAKed with no state change, and so is a 0x1A 06
        # DATA-on SET while the current mode is outside the set — the bench
        # IC-705 behaviour (26 00 03 01 01 = CW+DATA is NAKed).
        self._data_capable_modes: frozenset[int] | None = data_capable_modes
        # See the ctor docstring: the open marker's sequence number carries
        # this offset; the counter itself advances by one regardless.
        self.civ_tx_seq_jump: int = civ_tx_seq_jump
        self.open_marker_delay_s: float = open_marker_delay_s
        self._ctl_mem_menu_items = _CTL_MEM_MENU_STARTUP_ITEMS.copy()
        if radio_addr == 0xA4:
            # IC-705 lan_probe: 01 16 01 28 is USB MOD Level (two BCD bytes).
            # On the IC-9700, 01 16 is the one-byte DATA MOD source selector.
            self._ctl_mem_menu_items[b"\x01\x16"] = (128, 2)
        self._ctl_mem_menu: dict[bytes, int] = {
            item: default
            for item, (default, _width) in self._ctl_mem_menu_items.items()
        }

        # Scope control state (recorded subcommands 10, 11, 12, 13 from scope_control window).
        self._scope_10: int = 0x01
        self._scope_11: int = 0x00
        self._scope_12: int = 0x00
        self._scope_13: int = 0x01
        self._scope_stream = scope_stream
        self._scope_blank_waves = scope_blank_waves and scope_stream
        # wfview-mode scope span (MOR-4436): what the ``27 15`` value
        # means — the same ``"half_width"`` / ``"full_width"`` vocabulary
        # as the profile ``[scope].span_preset_semantics`` field. None =
        # ``27 15`` not modelled (today's NAK fallthrough). The wire value
        # in Hz (public: tests set it directly); initial 192_000 is the
        # recorded G7250 reading.
        if scope_span_value_bytes not in (5, 6):
            raise ValueError(
                "scope_span_value_bytes must be 5 or 6 "
                f"(Icom frequency-field widths), got {scope_span_value_bytes}"
            )
        self.span_preset_semantics: Literal["half_width", "full_width"] | None = (
            span_preset_semantics
        )
        self.scope_span_value_bytes: int = scope_span_value_bytes
        self.scope_span_wire_hz: int = 192_000
        self._scope_speed = {0x00: 0x01, 0x01: 0x00}  # MAIN mid, SUB fast in w55
        self._scope_templates = (
            _load_scope_templates(radio_addr, dual_receiver=dual_receiver)
            if scope_stream
            else {}
        )
        self._scope_template_index = {0x00: 0, 0x01: 0}
        self._scope_due: dict[int, float] = {}
        self._scope_task: asyncio.Task[None] | None = None

        # Behaviour flags for edge-case tests
        self.auth_fail: bool = False
        self.response_delay: float = 0.0  # extra sleep before sending a response
        # LAN CI-V echo (recorded IC-7610 behaviour): every CI-V DATA frame
        # addressed to the radio is sent back byte-identical before its
        # reply. The production client drops it in ``_route_civ_frame``
        # (``src/rigplane/runtime/_civ_rx.py``: a frame whose sender is not
        # the radio address never routes), so CI-V routing ignores it.
        self.lan_civ_echo: bool = lan_civ_echo
        self._write_confirmation: Literal["ack", "echo"] = write_confirmation
        # wfview-mode discovery (MOR-4436): "i_am_here" answers AYT with
        # I-Am-Here on the CI-V and audio ports (recorded IC-7610);
        # "ping" answers one radio-originated ping REQUEST instead.
        self.substream_discovery: Literal["i_am_here", "ping"] = substream_discovery

        # ----------------------------------------------------------------
        # Session-lifecycle modelling (additive; all opt-in)
        # ----------------------------------------------------------------
        # When ``single_owner`` is True the radio behaves like a real IC-7610:
        # it tracks ONE owning session keyed by (remote_addr, control my_id).
        # A conninfo from a different owner while a session is held is rejected
        # with civ_port=0 + error=0xFFFFFFFF (previous-session-active). The held
        # session is freed immediately on the session owner's token-remove or
        # the CI-V stream owner's OpenClose(close) — the production client
        # sends OpenClose from its CI-V socket, a different (addr, sender_id)
        # from the control socket's owner — a token-remove or close from any
        # other source is a no-op — and otherwise auto-released after
        # ``keepalive_hold_s`` of silence.
        self.single_owner: bool = single_owner
        self.keepalive_hold_s: float = keepalive_hold_s
        # Audio-port listener switch: default off, when the status reply
        # advertises the dummy port and nothing listens.
        self.enable_audio: bool = enable_audio
        # Optional RX audio source (``rx_source.py``); None keeps the ramp.
        # Must be set before ``_audio_init`` reads it below.
        self._rx_source: RxSource | None = rx_source
        # Owner identity = (remote_addr, my_id); None when no session is held.
        self._owner: tuple[tuple[str, int], int] | None = None
        self._keepalive_timer: asyncio.TimerHandle | None = None
        # Force civ_port=0 (not-ready, NOT a busy reject) until this monotonic
        # deadline — drives CONNECTING -> COOLDOWN -> CONNECTING without a
        # 0xFFFFFFFF reject. 0.0 means "always available".
        self._civ_unavailable_until: float = 0.0

        # Opt-in stateful PTT (MOR-3251): default OFF keeps the pre-hook
        # behaviour byte-for-byte (GET always OFF, every SET NAK). The new
        # handling lives in the native CI-V dispatcher
        # ``_dispatch_civ_native``, which ``_handle_civ_data`` reaches only
        # after the sequence-gap gate and after the LAN echo — recorded
        # IC-7610 order for every request.
        self._stateful_ptt: bool = stateful_ptt
        self._ptt_on_session_loss: Literal["hold", "release"] = ptt_on_session_loss
        self._ptt_state: bool = False
        # Every simulated PTT state change as (monotonic time, new state):
        # wire SETs, power-off and ptt_on_session_loss="release" at session
        # end. Wire SETs are additionally recorded in ``ptt_set_writes`` as
        # (monotonic time, on).
        self.ptt_transitions: list[tuple[float, bool]] = []
        self.ptt_set_writes: list[tuple[float, bool]] = []
        # The receiver each off-to-on change transmitted on (``transmit_rule``).
        self.key_downs: list[VfoRecord] = []
        self._transmit_rule = transmit_rule
        if transmit_rule is not None:
            if not stateful_ptt:
                raise ValueError("transmit_rule requires stateful_ptt")
            for split in (False, True):  # refuse a receiver this radio lacks
                self.vfo(transmit_rule.side(split))

        # Fault injection
        self.drop_rate: float = drop_rate  # probability [0,1] of dropping a reply
        self._stall_until: float = 0.0  # suppress unsolicited CI-V until this time
        # Declarative per-port/per-direction fault plan (sits BESIDE the legacy
        # knobs above: it has its own seeded RNG and never touches their state).
        # None = no plan, every stream passes through untouched.
        self.fault_plan: FaultPlan | None = fault_plan
        # Recorded answer table (opt-in, additive): a request the native
        # CI-V handlers NAK — or that has no native handler — is answered
        # from the recorded rows before the final NAK (``_dispatch_civ``).
        # None = no table, the pre-mount behaviour.
        self.recorded_answers: RecordedAnswerTable | None = recorded_answers
        # Opt-in capture of inbound CI-V frames (default off): every
        # well-formed CI-V frame addressed to this radio is appended to
        # ``civ_frames_received`` in arrival order, whether the command is
        # implemented or NAKed. Lets a test assert the exact bytes the
        # production stack put on the wire without re-implementing the
        # command builders.
        self.capture_civ_frames: bool = capture_civ_frames
        self.civ_frames_received: list[bytes] = []
        # Monotonic stamp of each captured frame (same order): the exact
        # dispatch boundary for leg-timing tests, which must not read it
        # through their own poll loop (a late wake moves time across legs).
        self.civ_frames_received_at: list[float] = []
        # Opt-in retention of client audio-frame payloads (default off):
        # ``audio_tx_frames`` entries carry the bytes after the 0x18 header
        # in ``payload`` (``b""`` when off, so long soaks retain no payload
        # bytes — the per-frame metadata list still grows).
        self.capture_tx_audio: bool = capture_tx_audio
        # Opt-in CI-V refusal hook (default off, additive): (cmd, sub) pairs the
        # simulator answers with a bare NAK (0xFA) instead of dispatching — a
        # radio that refuses a command it would normally take. An entry
        # ``(cmd, None)`` refuses every frame with that command byte; an entry
        # ``(cmd, sub)`` refuses only frames whose first payload byte is
        # ``sub``. The refused frame's state effect never applies.
        self.refused_civ_commands: set[tuple[int, int | None]] = set()
        self.refused_count: int = 0  # CI-V frames answered NAK by the hook
        # wfview-mode ignored commands (MOR-4436): (cmd, sub) pairs
        # confirmed exactly as an applied write would be while running no
        # handler, so no state changes (see ``_dispatch_civ``).
        self.ignored_civ_commands: set[tuple[int, int | None]] = set(
            ignored_civ_commands or ()
        )
        self.ignored_count: int = 0  # CI-V frames confirmed by the hook
        # Scheduled events (reboot / keepalive silence / drop_session) —
        # absolute deadlines, 0.0 = inactive.
        self._down_until: float = 0.0  # reboot: radio "powered off" until then
        self._busy_until: float = 0.0  # post-reboot busy-reject window
        self._keepalive_silent_until: float = 0.0  # pings received, not answered
        # CI-V standby scenario (test knob, NOT recorded radio behaviour):
        # while True the CI-V port emits nothing for CI-V DATA (no echo, no
        # reply, no retransmit requests) but still advances sequence
        # tracking and consumes held gap packets without processing them,
        # so turning standby off resumes cleanly; discovery,
        # pings and OpenClose still work, and the control port is unaffected.
        self._civ_standby: bool = False
        # CI-V data not yet delivered after a LAN connect: for this many
        # seconds after the first accepted OpenClose(open) of each login the
        # simulator answers nothing on CI-V while pings and discovery still
        # work (a radio that is off, busy or still starting). The 12-14 s
        # "silence" once seen on the bench IC-705 was client-side, the
        # ordered-ingress stale anchor fixed in MOR-4416, not recorded radio
        # behaviour. Reusable for any smoke of the connect path; 0 keeps
        # replies prompt.
        self.civ_silent_after_open_s: float = max(0.0, civ_silent_after_open_s)
        self._civ_silent_armed_for: object = None
        self._civ_silence_token = 0
        # Power-off notice window (recording w2): non-zero from the 0x90
        # notice until ``_begin_dark`` runs — in that span the radio answers
        # discovery and pings only, then goes dark (``_on_packet``). It is a
        # state, not a wall-clock deadline: the dark phase starts with a loop
        # timer, and a gate that expired on the clock let a login or token-ack
        # sent between the recorded ~0.02 s and the timer's run be answered
        # by a radio that is already dark (MOR-6908).
        self._poweroff_notice_until: float = 0.0
        # Held-open notice window: the (down_for, busy_for) of the dark phase
        # that ``end_notice_window`` starts.
        self._held_notice_dark: tuple[float, float] | None = None
        self.reboot_count: int = 0  # number of simulated reboots started
        # Retransmit-request packets sent on the CI-V port so far (each
        # round sends two while a sequence gap is open).
        self.civ_retransmit_requests: int = 0
        # What each round asked for: ``(monotonic time, runs)`` per
        # contiguous missing run, bounded to the last 4096 rounds. Lets a
        # test tell a client that skips requests apart from the radio pace.
        self.civ_retransmit_request_log: deque[
            tuple[float, tuple[tuple[int, int], ...]]
        ] = deque(maxlen=4096)
        # Orphan CI-V stream state (MOR-3418 slice G): ``(next_expected,
        # missing, died_at)`` kept when a held session's hold expires on
        # its own. None when the knob is off, after a clean end, a reboot,
        # consumption by one opener, or the unclaimed expiry.
        self.civ_state_survives_unclean_end: bool = civ_state_survives_unclean_end
        self.orphan_civ_state_expiry_s: float = orphan_civ_state_expiry_s
        self.civ_inherited_fills_per_round: int = civ_inherited_fills_per_round
        self.civ_inherited_drop_unanswered_rounds: int = (
            civ_inherited_drop_unanswered_rounds
        )
        self._civ_orphan: tuple[int, frozenset[int], float] | None = None
        # Monotonic time of the held session's last keepalive refresh
        # (claim or live-token renewal): the death stamp of an orphan.
        self._keepalive_last_refresh: float = 0.0
        # Tokens issued before a reboot or drop; control packets carrying one
        # are ignored.
        self._retired_tokens: set[int] = set()
        self._rng = random.Random(0xC0FFEE)

        # Autonomous state + unsolicited CI-V streaming
        self.unsolicited_civ: bool = unsolicited_civ
        self.unsolicited_interval_s: float = unsolicited_interval_s
        self._unsolicited_task: asyncio.Task[None] | None = None
        # Last CI-V client (set on OpenClose(open)) — target for unsolicited frames.
        self._civ_owner_addr: tuple[str, int] | None = None
        # The owner's address is kept after its stream ends (sequence tracking),
        # so this says whether autonomous frames may still be sent to it.
        self._civ_stream_open: bool = False
        self._civ_owner_id: int = 0
        # Scope output belongs to a currently open CI-V owner epoch. The
        # legacy owner address remains after graceful close for other paths.
        self._scope_owner_open: bool = False
        self.civ_openclose_history: deque[dict[str, object]] = deque(maxlen=256)
        # Post-event fence (reboot / drop_session): CI-V data is ignored until
        # a fresh OpenClose(open) — and only the client whose fresh login's
        # own conninfo was accepted after the event may lift the fence with
        # its own open (MOR-3315: a stale client's OpenClose(open) gets no
        # stream).
        self._fence_civ_until_open: bool = False
        # Fence permission is per client, not a shared flag: after the event
        # only the client whose fresh login's own conninfo request was
        # accepted (CI-V port returned) may lift the fence
        # with its own OpenClose(open) — identified by that conninfo's IP
        # plus the CI-V port it declared (the u32 at 0x7C, big-endian —
        # ``core/auth.py``: ``build_conninfo_packet`` packs
        # ``civ_local_port`` there, the bound local port the production
        # client opens its CI-V stream from in
        # ``runtime/_control_phase.py``: ``_connect_once`` /
        # ``soft_reconnect``). A conninfo from any other socket, or one the
        # radio busy-rejects, leaves the permission where it was (MOR-3340).
        # See ``_fence_open_allowed_for`` for the fallback when no port is
        # declared.
        self._fence_login_ip: str | None = None
        self._fence_login_civ_port: int | None = None
        # Every CI-V address that the accepted conninfo of a logged-in client
        # declared (port 0 = none declared, any port of that IP), the clients
        # that logged in, and the strangers already logged. See
        # ``_civ_stranger``.
        self._logged_in: set[tuple[tuple[str, int], int]] = set()
        self._declared_civ_addrs: dict[
            tuple[tuple[str, int], int], set[tuple[str, int]]
        ] = {}
        self._civ_strangers: set[tuple[str, int]] = set()
        # The reboot fence also ignores CI-V-port pings; the drop_session fence
        # does not (recorded: the CI-V port keeps answering pings after a drop).
        self._fence_blocks_pings: bool = False
        # (addr, sender_id) of the last accepted login — target for the
        # unsolicited conninfo notice when no session is held.
        self._last_login: tuple[tuple[str, int], int] | None = None
        self.unsolicited_sent: int = 0  # count of autonomous frames emitted
        # CI-V sequence-gap tracking, per CI-V client keyed by
        # ((host, port), sender_id): missing client numbers stall
        # tracked-packet processing until the fill arrives, while the radio
        # repeats the retransmit request twice every 0.1 s (recorded IC-7610
        # behaviour, ``tests/fixtures/ic7610/retransmit_gaps.jsonl``).
        # Tracker lifetime is the radio session, not the OpenClose: a
        # re-sent OpenClose(open) never restarts tracking (MOR-3361); the
        # map is cleared only by a new accepted login, a conninfo claiming
        # a new session, ``drop_session`` or reboot.
        self._civ_gap: dict[tuple[tuple[str, int], int], _CivGapState] = {}
        self._civ_gap_task: asyncio.Task[None] | None = None
        # The retransmit-request pacing reads only this clock; every other
        # ``time.monotonic`` use in the simulator keeps the wall clock, so
        # the default is behaviour-identical to a hardcoded call. The repeat
        # loop's tick timer itself is the event loop's own (``asyncio.sleep``).
        self.clock: Callable[[], float] = clock if clock is not None else time.monotonic
        # Counters / observability for simulator-fidelity tests
        self.busy_rejects: int = 0  # number of 0xFFFFFFFF rejects sent
        self.released_count: int = 0  # number of sessions freed (any path)
        self.last_release_reason: str | None = None
        # Fresh sessions claimed (unheld -> held). Unlike the owner
        # identity — which a reconnecting client may legitimately reuse
        # (same UDP source port and my_id) — this distinguishes a new
        # session from a refresh of the held one (MOR-4214).
        self.session_claims: int = 0
        # Callers of ``wait_session_released``, woken by ``_release_session``.
        self._release_waiters: list[asyncio.Future[str]] = []
        self._login_count: int = 0  # accepted logins
        # Control-plane trail (test diagnostics, MOR-6908): ``(clock, text)``
        # of what the control port did about a session — logins it answered
        # with the token each carried, releases and token epochs it ended,
        # conninfo it accepted, refused or ignored — newest last. A handshake
        # test that timed out prints it to say which side went quiet.
        self.control_events: deque[tuple[float, str]] = deque(maxlen=128)
        self._openclose_open_count: int = 0  # CI-V OpenClose(open) received
        self._audio_init()  # audio-port state (RX streamer, TX sink)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Bind all three UDP servers and make the ports available."""
        loop = asyncio.get_running_loop()

        ctrl_transport, ctrl_proto = await loop.create_datagram_endpoint(
            lambda: _MockProtocol(self, "ctrl"),
            local_addr=(self._host, self._ctrl_port_hint),
        )
        self._ctrl_udp = ctrl_transport
        self._ctrl_proto = ctrl_proto
        sockname = ctrl_transport.get_extra_info("sockname")
        self._actual_ctrl_port = sockname[1]

        civ_transport, civ_proto = await loop.create_datagram_endpoint(
            lambda: _MockProtocol(self, "civ"),
            local_addr=(self._host, self._civ_port_hint),
        )
        self._civ_udp = civ_transport
        self._civ_proto = civ_proto
        sockname = civ_transport.get_extra_info("sockname")
        self._actual_civ_port = sockname[1]

        # The audio listener binds after the CI-V port so it can try the
        # adjacent port (the status reply advertises the bound port).
        # Off by default: nothing listens and nothing answers, while the
        # status reply still advertises the dummy port as before.
        if self.enable_audio:
            await self._audio_start()

        if self.unsolicited_civ:
            self._unsolicited_task = asyncio.get_running_loop().create_task(
                self._unsolicited_loop()
            )
        self._civ_gap_task = asyncio.get_running_loop().create_task(
            self._civ_gap_loop()
        )
        if self._scope_stream:
            self._scope_task = asyncio.get_running_loop().create_task(
                self._scope_loop()
            )

        logger.debug(
            "MockIcomRadio started — ctrl=%d civ=%d audio=%d",
            self._actual_ctrl_port,
            self._actual_civ_port,
            self._actual_audio_port,
        )

    async def stop(self) -> None:
        """Close all UDP servers and tear down background tasks/timers."""
        self._scope_end_session()
        if self._scope_task is not None:
            self._scope_task.cancel()
            try:
                await self._scope_task
            except (asyncio.CancelledError, Exception):
                pass
            self._scope_task = None
        await self._audio_stop()
        if self._keepalive_timer is not None:
            self._keepalive_timer.cancel()
            self._keepalive_timer = None
        if self._unsolicited_task is not None:
            self._unsolicited_task.cancel()
            try:
                await self._unsolicited_task
            except (asyncio.CancelledError, Exception):
                pass
            self._unsolicited_task = None
        if self._civ_gap_task is not None:
            self._civ_gap_task.cancel()
            try:
                await self._civ_gap_task
            except (asyncio.CancelledError, Exception):
                pass
            self._civ_gap_task = None
        if self._ctrl_udp is not None:
            self._ctrl_udp.close()
            self._ctrl_udp = None
        if self._civ_udp is not None:
            self._civ_udp.close()
            self._civ_udp = None
        self._civ_proto = None
        self._ctrl_proto = None
        logger.debug("MockIcomRadio stopped")

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def control_port(self) -> int:
        """Actual bound control port number."""
        return self._actual_ctrl_port

    @property
    def civ_port(self) -> int:
        """Actual bound CI-V port number."""
        return self._actual_civ_port

    @property
    def session_held(self) -> bool:
        """True when a session is currently owned (single-owner mode)."""
        return self._owner is not None

    def _note_control(self, text: str) -> None:
        """Append one line to :attr:`control_events` (test diagnostics)."""
        self.control_events.append((self.clock(), text))

    async def wait_session_released(self) -> str | None:
        """Wait for the held session to end; return why (``last_release_reason``).

        If no session is held, returns at once with the reason the last one
        ended (``None`` if none ever did), so a release that landed before
        this call keeps its reason. A client's token-remove, DISCONNECT or
        OpenClose(close) is a UDP datagram the simulator handles only when it
        is delivered, which is not always the next loop iteration (WSL2
        mirrored loopback adds about 0.1 ms). Wait here instead of reading
        :attr:`session_held` right after the client's send returns, and check
        the reason against :attr:`CLIENT_END_REASONS`: a hold expiry
        (``keepalive_timeout``) also ends the session.
        """
        if self._owner is None:
            return self.last_release_reason
        waiter: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._release_waiters.append(waiter)
        try:
            return await waiter
        finally:
            if waiter in self._release_waiters:
                self._release_waiters.remove(waiter)

    @property
    def owner(self) -> tuple[tuple[str, int], int] | None:
        """Current owner identity ``((host, port), my_id)`` or ``None``.

        The identity is not unique across sessions: a reconnecting client
        may reuse both its UDP source port and its ``my_id``. To tell a
        fresh session from a refreshed one, compare :attr:`session_claims`
        across the event instead of this tuple.
        """
        return self._owner

    @property
    def login_count(self) -> int:
        """Number of accepted logins (auth-fail responses are not counted)."""
        return self._login_count

    @property
    def openclose_open_count(self) -> int:
        """CI-V OpenClose(open) packets received, accepted or fenced."""
        return self._openclose_open_count

    @property
    def civ_gap_open(self) -> bool:
        """True while any client sequence number is missing on the CI-V port."""
        return any(t.missing for t in self._civ_gap.values())

    @property
    def ptt_on(self) -> bool:
        """Simulated PTT state (only meaningful with ``stateful_ptt=True``)."""
        return self._ptt_state

    def _set_simulated_ptt(self, on: bool, *, wire_set: bool) -> None:
        """Flip the simulated PTT state and record the transition."""
        if wire_set:
            self.ptt_set_writes.append((time.monotonic(), on))
        if on != self._ptt_state:
            self.ptt_transitions.append((time.monotonic(), on))
            if on and self._transmit_rule is not None:
                self.key_downs.append(self.vfo(self._transmit_rule.side(self.split_on)))
        self._ptt_state = on

    @property
    def split_on(self) -> bool:
        """The simulator's own Split state (``0F``)."""
        return self._split_on

    @property
    def selected_receiver(self) -> TransmitSide:
        """The receiver the simulator itself has selected (``07 D0``/``D1``)."""
        return "SUB" if self._selected_receiver else "MAIN"

    def vfo(self, receiver: TransmitSide) -> VfoRecord:
        """The simulator's own values for *receiver*, whichever is selected."""
        if receiver == "SUB" and not self._dual_receiver:
            raise ValueError("this simulated radio has no SUB receiver")
        if receiver == "MAIN_UNSELECTED" and self._dual_receiver:
            raise ValueError("MAIN_UNSELECTED is for a radio without SUB")
        if receiver == self.selected_receiver:
            frequency, mode = self._frequency, self._mode
        else:
            frequency, mode = self._unselected_frequency, self._unselected_mode
        return VfoRecord(receiver, frequency, Mode(mode).name)

    # ------------------------------------------------------------------
    # Session-lifecycle test knobs
    # ------------------------------------------------------------------

    def force_civ_unavailable_for(self, seconds: float) -> None:
        """Force ``civ_port=0`` (not-ready, NOT a busy reject) for a window.

        This drives the client's CONNECTING -> COOLDOWN -> CONNECTING path
        without emitting a ``0xFFFFFFFF`` previous-session-active reject. After
        the window the next conninfo gets a real CI-V port.
        """
        self._civ_unavailable_until = time.monotonic() + max(0.0, seconds)

    def clear_civ_unavailable(self) -> None:
        """Immediately make the CI-V port available again."""
        self._civ_unavailable_until = 0.0

    def stall_for(self, seconds: float) -> None:
        """Stop emitting unsolicited CI-V for ``seconds`` to trip the watchdog."""
        self._stall_until = time.monotonic() + max(0.0, seconds)

    def free_session(self, reason: str = "manual") -> None:
        """Release the held session immediately (test helper).

        Like every other session end (owner token-remove, disconnect,
        OpenClose close, hold expiry, ``drop_session``, reboot) this also
        ends the token epoch, so later renewals with the old token are
        rejected.
        """
        self._release_session(reason)
        self._retire_token()

    def _arm_civ_silence_after_open(self) -> None:
        """Start the ``civ_silent_after_open_s`` window once per login."""
        if self.civ_silent_after_open_s <= 0:
            return
        login = self._owner if self._owner is not None else self._last_login
        if login is None or login == self._civ_silent_armed_for:
            return
        self._civ_silent_armed_for = login
        self._civ_silence_token += 1
        self.civ_standby(True)
        asyncio.get_running_loop().call_later(
            self.civ_silent_after_open_s,
            self._end_civ_silence,
            self._civ_silence_token,
        )

    def _end_civ_silence(self, token: int) -> None:
        """End the window, unless a later login replaced it."""
        if token == self._civ_silence_token:
            self.civ_standby(False)

    def civ_standby(self, on: bool) -> None:
        """Turn the CI-V standby scenario on or off (test helper).

        While on, the CI-V port emits nothing for CI-V DATA — no echo, no
        reply, no retransmit requests — but still advances sequence
        tracking for tracked packets, and the gap drain still consumes
        held packets without processing them, so turning standby off
        resumes cleanly. CI-V-port pings stay answered, and the control
        port keeps answering pings and renewals. This is a simulator
        scenario for tests, NOT recorded radio behaviour — network
        standby is unrecorded.
        """
        self._civ_standby = bool(on)

    def clear_captured_civ_frames(self) -> None:
        """Drop all CI-V frames recorded so far (test helper)."""
        self.civ_frames_received.clear()
        self.civ_frames_received_at.clear()

    # ------------------------------------------------------------------
    # Scheduled events (reboot / keepalive silence / drop_session)
    # ------------------------------------------------------------------

    def reboot(
        self,
        *,
        at: float,
        down_for: float,
        busy_for: float = 0.5,
        notice: bool = False,
        hold_notice_window: bool = False,
    ) -> None:
        """Schedule a simulated radio reboot.

        Power-off always releases simulated PTT in both session-loss modes.
        At ``at`` seconds from now the radio "powers off" for ``down_for``
        seconds: it answers nothing on either port, forgets the held session
        (``free_session`` path), drops the CI-V owner, rotates its token and
        restarts CI-V sequence numbering. Until the client whose fresh
        login's own conninfo is accepted completes an OpenClose(open) from
        the CI-V port that conninfo declared (see
        ``_fence_open_allowed_for``), CI-V data and CI-V-port pings from
        pre-reboot clients are ignored — a rebooted radio does
        not serve a stale client that never logs in again (MOR-3315);
        control-port pings are still answered. Token
        packets (0x40) other than renewals, and conninfo (0x90),
        carrying a pre-reboot token are ignored as well; renewals
        with a retired token are answered with the recorded reject;
        ``docs/internals/protocol.md`` does not describe what an IC-7610 does
        with a stale token, so "ignored" is this simulator's assumption, not
        a recorded radio behaviour. It then answers conninfo
        requests with a previous-session-active busy reject (``0xFFFFFFFF``)
        for ``busy_for`` seconds — modelled on the single-owner reject in
        ``_conninfo_status`` — after which conninfo is served normally.

        With ``notice=True`` the recorded power-off order (IC-7610 recording
        w2) is replayed before going dark: first the unsolicited 0x90
        conninfo notice (busy=0, "session free") goes to the client's control
        address, then for ~0.02 s the radio still answers
        AreYouThere/AreYouReady on both ports and pings on the control port
        — CI-V-port pings from the pre-reboot client stay fenced, like all
        its CI-V traffic after a reboot — then total silence. The default
        ``False`` keeps the pre-notice behaviour for existing tests.

        ``hold_notice_window=True`` (with ``notice=True``) keeps that window
        open until the test calls ``end_notice_window``. A test that asserts
        the ORDER of the phases, not the recorded 0.02 s, uses it: its probes
        cross the same event loop as the simulator, and one that is read
        20 ms late (a cold process, a loaded runner) lands after the radio
        went dark.

        Must be called from inside the running event loop.
        """
        loop = asyncio.get_running_loop()
        loop.call_later(
            max(0.0, at),
            self._begin_reboot,
            max(0.0, down_for),
            max(0.0, busy_for),
            notice,
            hold_notice_window,
        )

    def end_notice_window(self) -> None:
        """End a window held open by ``reboot(..., hold_notice_window=True)``:
        the radio goes dark now, for the ``down_for`` of that reboot."""
        held, self._held_notice_dark = self._held_notice_dark, None
        if held is None:
            raise RuntimeError("no held power-off notice window to end")
        self._poweroff_notice_until = 0.0
        self._begin_dark(*held)

    def _begin_reboot(
        self,
        down_for: float,
        busy_for: float,
        notice: bool = False,
        hold_notice_window: bool = False,
    ) -> None:
        if notice:
            # Recorded power-off order (recording w2): the 0x90 notice goes
            # out first, then a ~0.02 s window in which discovery and pings
            # are still answered (gated in ``_on_packet``), then darkness.
            target = self._owner or self._last_login
            if target is not None:
                self._send_conninfo_notice(*target)
            if hold_notice_window:
                self._poweroff_notice_until = float("inf")
                self._held_notice_dark = (down_for, busy_for)
            else:
                self._poweroff_notice_until = (
                    time.monotonic() + _POWER_OFF_NOTICE_WINDOW_S
                )
                asyncio.get_running_loop().call_later(
                    _POWER_OFF_NOTICE_WINDOW_S, self._begin_dark, down_for, busy_for
                )
        else:
            self._begin_dark(down_for, busy_for)
        if self._stateful_ptt:
            self._set_simulated_ptt(False, wire_set=False)
        self._release_session("reboot")
        self._civ_owner_addr = None
        self._civ_owner_id = 0
        self._civ_gap.clear()  # the stream epoch ends with the reboot
        self._retire_token()
        self._civ_seq = 1
        # Shut out the pre-reboot clients until the one that logs in afresh
        # opens from the CI-V port its conninfo declared — a rebooted radio
        # does not serve stale clients.
        self._fence_civ_until_open = True
        self._fence_blocks_pings = True
        self._fence_login_ip = None
        self._fence_login_civ_port = None
        self.reboot_count += 1
        logger.debug("Mock: reboot — down %.2fs, then busy %.2fs", down_for, busy_for)

    def _begin_dark(self, down_for: float, busy_for: float) -> None:
        """Start the powered-off window (and the busy window after it)."""
        now = time.monotonic()
        self._poweroff_notice_until = 0.0  # the notice window is over: dark
        self._down_until = now + down_for
        self._busy_until = self._down_until + busy_for

    def drop_session(self, *, at: float, notice: bool = True) -> None:
        """Schedule a radio-initiated LAN session drop (recorded IC-7610
        behaviour, bench capture MOR-2625/2627).

        At ``at`` seconds from now the radio frees the held session (the same
        ``_release_session`` path ``reboot`` uses), rotates its token, stops
        unsolicited CI-V and fences the dropped client off the CI-V data
        stream: CI-V DATA from that client is ignored while pings on both
        ports are still answered (recorded: the CI-V port keeps answering
        pings) — the fence lifts only for the client whose fresh login's
        own conninfo is accepted, once its OpenClose(open) arrives from the
        CI-V port that conninfo declared (see ``_fence_open_allowed_for``). With
        ``notice=True`` one unsolicited 0x90 conninfo notice (busy=0,
        "session free"; recorded layout in ``_conninfo_notice``) is sent to
        the dropped client's control address ~0.1 s after the drop. The
        notice targets the current session owner, or the last accepted login
        when no session is held; with neither, no notice is sent.

        Must be called from inside the running event loop.
        """
        loop = asyncio.get_running_loop()
        loop.call_later(max(0.0, at), self._begin_drop_session, notice)

    def _begin_drop_session(self, notice: bool) -> None:
        target = self._owner or self._last_login
        self._release_session("drop_session")
        self._civ_owner_addr = None
        self._civ_owner_id = 0
        self._civ_gap.clear()  # the stream epoch ends with the drop
        self._retire_token()
        self._fence_civ_until_open = True
        self._fence_blocks_pings = False  # recorded: pings keep being answered
        # The fence permission resets with the event: only an accepted
        # conninfo from a fresh login re-grants it, and only to that client.
        self._fence_login_ip = None
        self._fence_login_civ_port = None
        if notice and target is not None:
            asyncio.get_running_loop().call_later(
                _DROP_NOTICE_DELAY_S, self._send_conninfo_notice, *target
            )
        logger.debug("Mock: session dropped (notice=%s)", notice)

    def keepalive_silence(self, *, at: float, for_seconds: float) -> None:
        """Schedule a window where keepalives are received but never answered.

        From ``at`` seconds from now, for ``for_seconds`` seconds, ping
        requests on both ports get no reply; control-port pings still
        refresh the held session, and every other packet is answered as
        usual.

        Must be called from inside the running event loop.
        """
        loop = asyncio.get_running_loop()
        loop.call_later(
            max(0.0, at), self._begin_keepalive_silence, max(0.0, for_seconds)
        )

    def _begin_keepalive_silence(self, for_seconds: float) -> None:
        self._keepalive_silent_until = time.monotonic() + for_seconds
        logger.debug("Mock: keepalive silence for %.2fs", for_seconds)

    # ------------------------------------------------------------------
    # Session ownership (single-owner model)
    # ------------------------------------------------------------------

    def _audio_end_session(self, reason: str) -> None:
        """End both opt-in streams on the existing session-end paths."""
        super()._audio_end_session(reason)
        self._scope_end_session()

    def _release_session(self, reason: str) -> None:
        """Free the held session and cancel its keepalive timer.

        Ending the radio session also ends the audio stream epoch (every
        path through here: token-remove/logout, CI-V OpenClose(close),
        keepalive timeout, ``drop_session``, reboot).
        """
        if reason != "keepalive_timeout":
            # Any decided end drops a kept orphan: clean logout, explicit
            # ``free_session``, ``drop_session``/reboot. Only the hold
            # expiring on its own keeps it (see ``_expire_hold``).
            self._civ_orphan = None
        if self._keepalive_timer is not None:
            self._keepalive_timer.cancel()
            self._keepalive_timer = None
        self._civ_stream_open = False
        self._audio_end_session(reason)
        if self._owner is not None:
            logger.debug("Mock: session released (%s) owner=%s", reason, self._owner)
            self._owner = None
            self._note_control(f"release ({reason})")
            self.released_count += 1
            self.last_release_reason = reason
            waiters, self._release_waiters = self._release_waiters, []
            for waiter in waiters:
                if not waiter.done():
                    waiter.set_result(reason)
            # ptt_on_session_loss (opt-in, stateful PTT only): "release"
            # unkeys the simulated radio at the moment the session ends.
            # The real IC-7610 behaviour is UNRECORDED — TX is never
            # actuated on the bench — which is why the TX-under-fault
            # matrix covers both this and "hold".
            if (
                self._stateful_ptt
                and self._ptt_on_session_loss == "release"
                and self._ptt_state
            ):
                self._set_simulated_ptt(False, wire_set=False)

    def _retire_token(self) -> None:
        """End the current token epoch: retire the value, issue a fresh one.

        Renewals carrying the retired value are answered with the recorded
        reject instead of being dropped. Every end of a held session starts
        a new epoch — the session owner's token-remove, control disconnect,
        the CI-V stream owner's OpenClose close, hold expiry,
        ``drop_session`` and reboot — while a bare login never does.
        """
        old = self.token
        self._retired_tokens.add(old)
        self.token = (old + 0x9E3779B9) & 0xFFFFFFFF
        self._note_control(f"retire 0x{old:08X} -> 0x{self.token:08X}")

    def _renewal_live(self, token: int) -> bool:
        """True when a renewal token names the current token epoch.

        Every end of a held session on the wire retires the token (see
        ``_retire_token``), so equality with the current token is the whole
        check — no session-held guard: the rotation in ``_expire_hold``
        already rejects post-expiry renewals.
        """
        return token == self.token

    def _arm_keepalive(self) -> None:
        """(Re)start the keepalive auto-release timer for the held session."""
        if self._owner is None:
            return
        self._keepalive_last_refresh = time.monotonic()
        if self._keepalive_timer is not None:
            self._keepalive_timer.cancel()
        loop = asyncio.get_running_loop()
        self._keepalive_timer = loop.call_later(
            self.keepalive_hold_s,
            self._expire_hold,
        )

    def _expire_hold(self) -> None:
        """Release an un-renewed session and end its token epoch."""
        if self._owner is None:
            return
        self._keep_civ_orphan()
        self._release_session("keepalive_timeout")
        self._retire_token()

    def _keep_civ_orphan(self) -> None:
        """Keep the dying session's stream state as orphan state.

        Copies the stream owner's tracker (frontier plus gap list),
        stamped with the hold's last refresh. Only with the knob; a
        ``drop_session`` end keeps nothing (unrecorded). The live map is
        left alone: the orphan is a copy, not a move.
        """
        if not self.civ_state_survives_unclean_end:
            return
        tracker = None
        if self._civ_owner_addr is not None:
            tracker = self._civ_gap.get((self._civ_owner_addr, self._civ_owner_id))
        if tracker is None or tracker.next_expected is None:
            self._civ_orphan = None
            return
        self._civ_orphan = (
            tracker.next_expected,
            frozenset(tracker.missing),
            self._keepalive_last_refresh,
        )

    def _seed_tracker_from_orphan(self, key: tuple[tuple[str, int], int]) -> None:
        """Seed a new CI-V identity's tracker from the orphan state.

        A known identity keeps its numbering (MOR-3361). An unknown one
        opening within the expiry inherits frontier and gap list and
        consumes the orphan; past the expiry it starts clean.
        """
        if key in self._civ_gap:
            return
        orphan = self._civ_orphan
        if (
            orphan is not None
            and self.civ_state_survives_unclean_end
            and time.monotonic() - orphan[2] <= self.orphan_civ_state_expiry_s
        ):
            tracker = _CivGapState(key[0], key[1])
            tracker.next_expected = orphan[0]
            tracker.missing = set(orphan[1])
            tracker.inherited = True
            tracker.inherited_frontier = orphan[0]
            self._civ_gap[key] = tracker
            self._civ_orphan = None
            return
        self._civ_orphan = None
        self._civ_gap_ensure(key)

    def _claim_session(self, owner: tuple[tuple[str, int], int]) -> None:
        """Mark ``owner`` as the holder and arm the keepalive timer."""
        if self._owner is None:
            # An unheld radio accepting a conninfo opens a fresh session.
            self.session_claims += 1
        if self._owner != owner:
            # A newly claimed session starts sequence tracking over: the
            # previous session's CI-V numbering no longer applies
            # (MOR-3361). A refresh by the current holder keeps it — and
            # with it the audio stream (the recorded soft-reconnect shape).
            self._civ_gap.clear()
            self._audio_end_session("session_reclaimed")
            # A newly claimed session has no CI-V stream owner until its
            # own OpenClose(open): a close from the previous session's
            # stream identity must not end it.
            self._civ_owner_addr = None
            self._civ_owner_id = 0
        self._owner = owner
        self._arm_keepalive()

    def _refresh_keepalive(self, owner: tuple[tuple[str, int], int]) -> None:
        """Re-arm the keepalive timer if ``owner`` is the current holder."""
        if self.single_owner and self._owner == owner:
            self._arm_keepalive()

    def _conninfo_status(self, addr: tuple[str, int], sender_id: int) -> bytes:
        """Ownership-aware status reply for a conninfo (data-port request).

        Single-owner semantics:
          * a FOREIGN owner asking while a session is held -> busy reject
            (civ_port=0, error=0xFFFFFFFF);
          * the CI-V port forced unavailable -> not-ready (civ_port=0, error=0);
          * otherwise claim the session for this owner and return the CI-V port.

        When ``single_owner`` is False this preserves the legacy behaviour
        (always return the real CI-V port) so existing tests stay green.
        """
        # Post-reboot busy window (applies in both ownership modes): the radio
        # is up but not ready to hold a session yet.
        if time.monotonic() < self._busy_until:
            self.busy_rejects += 1
            return self._status_response(
                sender_id, civ_port=0, error=_ERR_PREV_SESSION_ACTIVE
            )

        if not self.single_owner:
            return self._status_response(sender_id)

        owner = (addr, sender_id)

        # Foreign held session -> previous-session-active reject.
        if self._owner is not None and self._owner != owner:
            self.busy_rejects += 1
            return self._status_response(
                sender_id, civ_port=0, error=_ERR_PREV_SESSION_ACTIVE
            )

        # CI-V port forced not-ready (cooldown driver; distinct from busy).
        if time.monotonic() < self._civ_unavailable_until:
            return self._status_response(sender_id, civ_port=0, error=_ERR_OK)

        # Available: claim (or refresh) the session for this owner.
        self._claim_session(owner)
        return self._status_response(sender_id)

    # ------------------------------------------------------------------
    # State setters (for test setup)
    # ------------------------------------------------------------------

    def set_frequency(self, hz: int) -> None:
        """Set the radio's current frequency (Hz)."""
        self._frequency = hz

    def set_mode(self, mode: int) -> None:
        """Set mode byte (e.g. 0x01=USB, 0x00=LSB)."""
        self._mode = mode

    def set_power(self, level: int) -> None:
        """Set RF power level (0-255)."""
        self._power = level

    def set_s_meter(self, value: int) -> None:
        """Set S-meter readback value (0-255)."""
        self._s_meter = value

    def set_swr(self, value: int) -> None:
        """Set SWR meter readback value (0-255)."""
        self._swr = value

    def set_squelch(self, level: int) -> None:
        """Set the squelch level read back by CI-V 0x14 0x03 (0-255)."""
        self._squelch = level

    def set_attenuator(self, db: int) -> None:
        """Set attenuator dB value (0, 3, 6, …, 45)."""
        self._attenuator = db

    def set_preamp(self, level: int) -> None:
        """Set preamp level (0=off, 1=PREAMP1, 2=PREAMP2)."""
        self._preamp = level

    def set_digisel(self, on: bool) -> None:
        """Set DIGI-SEL (IP+) state."""
        self._digisel = 1 if on else 0

    # ------------------------------------------------------------------
    # Packet dispatch
    # ------------------------------------------------------------------

    @staticmethod
    def _port_of(label: str) -> "Literal['control', 'civ']":
        return "control" if label == "ctrl" else "civ"

    def _send(
        self,
        proto: _MockProtocol,
        pkt: bytes,
        addr: tuple[str, int],
        label: str,
    ) -> None:
        """Single outbound funnel for every radio→client datagram.

        All handler replies go through here. With no ``fault_plan`` (or a
        no-op rule for this stream) this is a plain ``proto.send`` — the
        pre-plan behaviour, byte-for-byte. With a plan, the rule for
        (port, ``to_client``) decides drop/delay/duplicate/corrupt/truncate/
        reorder per packet; delayed emissions are scheduled on the loop.
        """
        _log_packet_diagnostic("out", label, pkt)
        if time.monotonic() < self._down_until:
            return  # reboot window: the radio is "powered off"
        plan = self.fault_plan
        port = self._port_of(label)
        if plan is None or plan.is_noop(port, "to_client"):
            proto.send(pkt, addr)
            return
        decided_at = time.monotonic()
        planned = plan.decide(port, "to_client", pkt, now=decided_at)
        if planned is None:
            # Held in the plan's reorder buffer: arm the flush deadline so a
            # short burst is emitted even if the window never fills.
            self._arm_reorder_flush(plan, port, "to_client", proto, addr, label)
            return
        self._deliver_planned(planned, "to_client", proto, addr, label, decided_at)

    def _deliver_planned(
        self,
        planned: list[tuple[float, bytes]],
        direction: Direction,
        proto: _MockProtocol,
        addr: tuple[str, int],
        label: str,
        decided_at: float | None = None,
    ) -> None:
        """Emit the plan's emissions for one packet.

        Delayed emissions re-check the reboot down-window when they fire: a
        packet the plan delayed into a reboot dies with the radio "off"
        instead of being delivered by a powered-down radio.

        ``decided_at`` is the clock reading the plan used for its delays. A
        delayed emission is armed at ``decided_at + delay`` (an absolute
        time), not "delay from whenever the loop gets here": the plan keeps
        ``preserve_order`` due times only 100 microseconds apart, and a
        loaded host can deschedule this thread for longer than that between
        the plan's clock read and a relative timer's own clock read, which
        shuffled adjacent packets.
        """
        loop = asyncio.get_running_loop()
        base = time.monotonic() if decided_at is None else decided_at
        for delay, payload in planned:
            if delay > 0.0:
                loop.call_at(
                    base + delay,
                    self._deliver_planned,
                    [(0.0, payload)],
                    direction,
                    proto,
                    addr,
                    label,
                )
            elif time.monotonic() >= self._down_until:
                if direction == "to_client":
                    proto.send(payload, addr)
                else:
                    self._receive(payload, addr, label, proto)

    def _arm_reorder_flush(
        self,
        plan: FaultPlan,
        port: Port,
        direction: Direction,
        proto: _MockProtocol,
        addr: tuple[str, int],
        label: str,
    ) -> None:
        """Schedule the reorder deadline for a stream with a held burst."""
        due = plan.flush_due_in(port, direction)
        if due is not None:
            asyncio.get_running_loop().call_later(
                due, self._flush_reorder, plan, port, direction, proto, addr, label
            )

    def _flush_reorder(
        self,
        plan: FaultPlan,
        port: Port,
        direction: Direction,
        proto: _MockProtocol,
        addr: tuple[str, int],
        label: str,
    ) -> None:
        """Reorder deadline fired: release the held burst through the gates."""
        self._deliver_planned(
            plan.flush(port, direction), direction, proto, addr, label
        )

    def _on_packet(
        self,
        data: bytes,
        addr: tuple[str, int],
        label: str,
        proto: _MockProtocol,
    ) -> None:
        """Entry point for all incoming packets.

        Inbound fault-plan hook: the rule for (port, ``from_client``) can
        drop, delay, duplicate, corrupt, truncate or reorder the datagram
        before the simulator parses it. With no plan (or a no-op rule) the
        packet goes straight to ``_receive`` — the pre-plan behaviour.
        """
        _log_packet_diagnostic("in", label, data)
        if time.monotonic() < self._down_until:
            return  # reboot window: the radio is "powered off"
        if self._poweroff_notice_until and not self._poweroff_notice_packet(data):
            # Recorded power-off window (recording w2): from the 0x90 notice
            # until the dark phase actually begins (``_begin_dark``, a loop
            # timer) only discovery and pings are answered. The gate ends
            # with that timer, not with the recorded ~0.02 s on the clock:
            # in the span between the two a login was accepted and the
            # conninfo that followed it went dark unheard (MOR-6908).
            return
        if label == "audio":
            # The fault plan covers control/CI-V only (``faults.py``:
            # ``Port``); audio packets go straight to the handler, which
            # applies its own silence gate.
            self._receive(data, addr, label, proto)
            return
        plan = self.fault_plan
        port = self._port_of(label)
        if plan is not None and not plan.is_noop(port, "from_client"):
            decided_at = time.monotonic()
            planned = plan.decide(port, "from_client", data, now=decided_at)
            if planned is None:
                # Held in the reorder buffer: arm the flush deadline (idle).
                self._arm_reorder_flush(plan, port, "from_client", proto, addr, label)
                return
            self._deliver_planned(
                planned, "from_client", proto, addr, label, decided_at
            )
            return
        self._receive(data, addr, label, proto)

    @staticmethod
    def _poweroff_notice_packet(data: bytes) -> bool:
        """True for the packets still answered in the power-off notice window.

        Recorded (IC-7610 recording w2): after the 0x90 notice the radio
        answers AreYouThere with I-Am-Here, AreYouReady with I-Am-Ready and
        one more ping reply before going dark.
        """
        n = len(data)
        if n < _HEADER_SIZE:
            return False
        ptype = struct.unpack_from("<H", data, 4)[0]
        if n == _HEADER_SIZE and ptype in (_PT_ARE_YOU_THERE, _PT_ARE_YOU_READY):
            return True
        return n == _PING_SIZE and ptype == _PT_PING

    def _receive(
        self,
        data: bytes,
        addr: tuple[str, int],
        label: str,
        proto: _MockProtocol,
    ) -> None:
        """Parse and dispatch one inbound datagram (post fault-plan)."""
        if len(data) < _HEADER_SIZE:
            return
        ptype = struct.unpack_from("<H", data, 4)[0]
        sender_id = struct.unpack_from("<I", data, 8)[0]
        seq = struct.unpack_from("<H", data, 6)[0]

        if self.response_delay > 0:
            asyncio.get_running_loop().call_later(
                self.response_delay,
                lambda: self._dispatch(data, addr, ptype, sender_id, seq, label, proto),
            )
        else:
            self._dispatch(data, addr, ptype, sender_id, seq, label, proto)

    def _dispatch(
        self,
        data: bytes,
        addr: tuple[str, int],
        ptype: int,
        sender_id: int,
        seq: int,
        label: str,
        proto: _MockProtocol,
    ) -> None:
        if label == "ctrl":
            self._ctrl_client_id = sender_id
            self._handle_ctrl(data, addr, ptype, sender_id, seq, proto)
        elif label == "civ":
            self._civ_client_id = sender_id
            self._handle_civ(data, addr, ptype, sender_id, seq, proto)
        elif label == "audio":
            self._handle_audio_packet(data, addr, ptype, sender_id, seq, proto)

    # ------------------------------------------------------------------
    # Control port
    # ------------------------------------------------------------------

    def _handle_ctrl(
        self,
        data: bytes,
        addr: tuple[str, int],
        ptype: int,
        sender_id: int,
        seq: int,
        proto: _MockProtocol,
    ) -> None:
        n = len(data)

        # Token renewal (0x40, requesttype=0x05): answered even when the
        # token names no live session — 00000000 for the current token, the
        # recorded ffffffff reject otherwise, exactly one reply. The
        # keepalive refresh is token-keyed: a renewal carrying the live
        # token extends the hold whatever its source (MOR-3349: the recorded
        # fact is about the token, not the socket). Renewal traffic from
        # the holder itself also extends the hold, as before.
        if n == 0x40 and data[0x15] == _TOKEN_RENEW:
            token = struct.unpack_from("<I", data, 0x1C)[0]
            if self._renewal_live(token):
                self._arm_keepalive()
                response = _ERR_OK
            else:
                self._refresh_keepalive((addr, sender_id))
                response = _ERR_TOKEN_REJECT
            self._send(
                proto, self._token_renew_reply(data, sender_id, response), addr, "ctrl"
            )
            return

        # Token packets (other than renewals, answered above) and conninfo
        # carrying a retired token: ignored.
        if n in (0x40, 0x90):
            token = struct.unpack_from("<I", data, 0x1C)[0]
            if token in self._retired_tokens:
                self._note_control(
                    f"ignore {'conninfo' if n == 0x90 else 'token packet'} "
                    f"sender=0x{sender_id:08X}: token 0x{token:08X} is retired"
                )
                return

        # Are You There → I Am Here
        if n == _HEADER_SIZE and ptype == _PT_ARE_YOU_THERE:
            self._discovered_control_ids.add(sender_id)
            self._send(proto, self._ctrl_pkt(_PT_I_AM_HERE, 0, sender_id), addr, "ctrl")
            return

        # Are You Ready → echo Are You Ready
        if n == _HEADER_SIZE and ptype == _PT_ARE_YOU_READY:
            self._send(
                proto, self._ctrl_pkt(_PT_ARE_YOU_READY, 0, sender_id), addr, "ctrl"
            )
            return

        # Ping request → Ping reply (refreshes the keepalive for the owner)
        if n == _PING_SIZE and ptype == _PT_PING and data[0x10] == 0x00:
            self._refresh_keepalive((addr, sender_id))
            if time.monotonic() < self._keepalive_silent_until:
                return  # keepalive_silence window: receive but never reply
            self._send(proto, self._ping_reply(data, sender_id), addr, "ctrl")
            return

        # Login (0x80 bytes)
        if n == 0x80:
            if (
                self._require_control_discovery
                and sender_id not in self._discovered_control_ids
            ):
                return
            # A login never starts a new token epoch by itself: the previous
            # token is retired only when the previous session actually ends
            # (owner token-remove, disconnect, OpenClose close, hold expiry,
            # drop_session, reboot) — never at login receipt. The radio
            # busy-rejects a second client while a session is held instead
            # of retiring the holder on the second login.
            self._send(proto, self._login_response(data, sender_id), addr, "ctrl")
            if not self.auth_fail:
                self._login_count += 1
                self._last_login = (addr, sender_id)
                self._logged_in.add(self._last_login)
                self._note_control(
                    f"login sender=0x{sender_id:08X}: token 0x{self.token:08X}"
                )
                # An accepted login starts a new radio session: past
                # CI-V numbering no longer applies (MOR-3361).
                self._civ_gap.clear()
                # The fence permission is NOT granted here: it is recorded
                # when this login's own conninfo request is accepted below
                # (MOR-3340) — otherwise a second login whose conninfo is
                # busy-rejected would still steal the permission from the
                # session owner.
            return

        # Token ack (0x40 bytes, requesttype=0x02) → send GUID conninfo
        if n == 0x40 and data[0x15] == _TOKEN_ACK:
            self._refresh_keepalive((addr, sender_id))
            self._send(proto, self._guid_conninfo(sender_id), addr, "ctrl")
            return

        # Token remove (0x40 bytes, requesttype=0x01) → graceful close: the
        # owner frees the session now and ends the token epoch, so later
        # renewals with it are rejected. In single-owner mode a remove from
        # any other source is a no-op: it neither frees nor retires. In
        # default mode no owner is tracked, so a remove retires only when
        # it carries the live token — a remove naming no session is a
        # no-op (the production client always sends its own token).
        if n == 0x40 and data[0x15] == _TOKEN_REMOVE:
            if self.single_owner:
                if self._owner == (addr, sender_id):
                    self._release_session("token_remove")
                    self._retire_token()
                else:
                    self._note_control(
                        f"token remove sender=0x{sender_id:08X}: no-op, "
                        f"owner={self._owner}"
                    )
            else:
                # No owned session here (default mode): the token is the
                # credential, not the sender id — the production client
                # derives each socket's id from its local port
                # (``core/transport.py``: ``my_id``), so its control and
                # audio ids differ and a sender-id match never fires for
                # it. A remove carrying the live token retires the epoch
                # and ends the audio stream with it; a remove naming no
                # session is a no-op (main's rule from #4142).
                if struct.unpack_from("<I", data, 0x1C)[0] == self.token:
                    self._retire_token()
                    self._civ_stream_open = False
                    self._audio_end_session("token_remove")
            return

        # Client conninfo (0x90 bytes, requesttype=0x03) → status with CI-V port
        if n == 0x90 and data[0x15] == 0x03:
            own_conninfo = (addr, sender_id) == self._last_login
            declared_port = (
                struct.unpack_from(">I", data, 0x7C)[0] if own_conninfo else None
            )
            reply = self._conninfo_status(addr, sender_id)
            if (addr, sender_id) in self._logged_in and _status_accepted(reply):
                self._declared_civ_addrs.setdefault((addr, sender_id), set()).add(
                    (addr[0], struct.unpack_from(">I", data, 0x7C)[0])
                )
            if own_conninfo and declared_port is not None and _status_accepted(reply):
                # The fresh login's own conninfo was accepted (CI-V port
                # returned): that client — and only that
                # client — may now lift the CI-V fence with its
                # OpenClose(open) (MOR-3315). A conninfo from any other
                # socket, or one that was busy-rejected, leaves the
                # permission where it was (MOR-3340).
                self._fence_login_ip = addr[0]
                self._fence_login_civ_port = declared_port
            if _status_accepted(reply) and (
                own_conninfo or self._owner == (addr, sender_id)
            ):
                # Learn the TX format it declares (production layout,
                # core/auth.py: build_conninfo_packet: tx codec at 0x73,
                # BE u32 tx sample rate at 0x78) so the sink frames and
                # the capture exports can label what they record. A bare
                # conninfo (zero rate, never sent by a real client)
                # teaches nothing.
                rx_sample_rate = struct.unpack_from(">I", data, 0x74)[0]
                if rx_sample_rate > 0:
                    # The RX stream is sized from the declared RX format.
                    self._audio_rx_format = RxAudioFormat(
                        codec=data[0x72], sample_rate=rx_sample_rate
                    )
                tx_sample_rate = struct.unpack_from(">I", data, 0x78)[0]
                if tx_sample_rate > 0:
                    self._audio_tx_format = TxAudioFormat(
                        codec=data[0x73], sample_rate=tx_sample_rate
                    )
            error = struct.unpack_from("<I", reply, 0x30)[0]
            civ_port = struct.unpack_from(">H", reply, 0x42)[0]
            verdict = (
                f"busy reject (0x{error:08X})"
                if error != _ERR_OK
                else f"accepted civ={civ_port}"
                if civ_port
                else "not-ready (civ_port=0)"
            )
            self._note_control(
                f"conninfo sender=0x{sender_id:08X} token="
                f"0x{struct.unpack_from('<I', data, 0x1C)[0]:08X} -> {verdict}"
            )
            self._send(proto, reply, addr, "ctrl")
            return

        # Disconnect → free a held session for this owner and end its token
        # epoch, so later renewals with it are rejected.
        if n == _HEADER_SIZE and ptype == _PT_DISCONNECT:
            self._discovered_control_ids.discard(sender_id)
            self._logged_in.discard((addr, sender_id))
            self._declared_civ_addrs.pop((addr, sender_id), None)
            self._note_control(f"disconnect sender=0x{sender_id:08X}")
            if self.single_owner and self._owner == (addr, sender_id):
                self._release_session("disconnect")
                self._retire_token()
            elif not self.single_owner and (addr, sender_id) == self._last_login:
                # Default mode: a disconnect carries no token, so the last
                # login is the identity — the control disconnect of the
                # client that logged in ends the audio stream (the
                # production client sends one per socket on logout,
                # ``core/transport.py``: ``disconnect``). A disconnect from
                # any other identity changes nothing. This is a simulator
                # choice; the recorded rule is the live-token remove above.
                self._civ_stream_open = False
                self._audio_end_session("disconnect")
            return

    # ------------------------------------------------------------------
    # CI-V port
    # ------------------------------------------------------------------

    def _civ_fenced(self, addr: tuple[str, int], sender_id: int) -> bool:
        """True when the post-event fence shuts this client out of the CI-V port.

        After a reboot or drop_session only the client that completed a fresh
        OpenClose(open) — tracked in ``_civ_owner_addr`` / ``_civ_owner_id`` —
        is served; CI-V data from anyone else is ignored. Whether the fence
        also ignores pings is decided by ``_fence_blocks_pings`` (True after a
        reboot, False after a drop).
        """
        return self._fence_civ_until_open and (addr, sender_id) != (
            self._civ_owner_addr,
            self._civ_owner_id,
        )

    def _fence_open_allowed_for(self, addr: tuple[str, int]) -> bool:
        """True when an OpenClose(open) from ``addr`` may lift the fence.

        Permission is per client: it belongs to the client whose fresh
        login's own conninfo request was accepted after the event
        (``_fence_login_ip`` / ``_fence_login_civ_port``). A declared port
        of 0 — the client reserved no local port — falls back to the login's
        IP alone, so a single-socket client that logs in afresh is still
        served (and, on a shared IP, any same-IP socket with it). No
        accepted conninfo since the event leaves every open fenced.
        """
        if self._fence_login_ip is None:
            return False  # no conninfo accepted since the event
        if addr[0] != self._fence_login_ip:
            return False
        if self._fence_login_civ_port == 0:
            return True  # no port declared → fall back to the login's IP
        return addr[1] == self._fence_login_civ_port

    def _civ_stranger(self, addr: tuple[str, int]) -> bool:
        """True for a CI-V address that no logged-in client declared.

        Fakes take their ports from the kernel, so a client of another fake,
        in this or another test process, can dial a port that now belongs to
        this one. Serving its OpenClose(open) would take the CI-V stream from
        the logged-in client, whose scope commands are then refused
        (MOR-5560). Only that open is ignored; discovery, pings, commands and
        close are handled as for any client. Until a logged-in client has
        declared an address, every open is served: tests that speak CI-V
        over a bare socket never log in.
        """
        declared = set().union(*self._declared_civ_addrs.values())
        if not declared or addr in declared or (addr[0], 0) in declared:
            return False
        if addr not in self._civ_strangers:
            self._civ_strangers.add(addr)
            logger.warning(
                "sim CI-V port %d: ignoring the open of %s:%d, which never "
                "logged in here",
                self._actual_civ_port,
                *addr,
            )
        return True

    def _handle_civ(
        self,
        data: bytes,
        addr: tuple[str, int],
        ptype: int,
        sender_id: int,
        seq: int,
        proto: _MockProtocol,
    ) -> None:
        n = len(data)

        # Are You There → I Am Here — or one radio-originated ping
        # REQUEST in wfview-mode discovery (recorded G7250, MOR-4436: the
        # CI-V port never sends I-Am-Here, it starts pinging instead).
        if n == _HEADER_SIZE and ptype == _PT_ARE_YOU_THERE:
            if self.substream_discovery == "ping":
                seq = self._civ_ping_seq
                self._civ_ping_seq = (seq + 1) & 0xFFFF
                self._send(proto, self._ping_request(sender_id, seq), addr, "civ")
                return
            reply = self._handshake_reply(data, ptype, sender_id)
            assert reply is not None  # matched above
            self._send(proto, reply, addr, "civ")
            return

        # Are You Ready → echo
        if n == _HEADER_SIZE and ptype == _PT_ARE_YOU_READY:
            reply = self._handshake_reply(data, ptype, sender_id)
            assert reply is not None  # matched above
            self._send(proto, reply, addr, "civ")
            return

        # Ping request → Ping reply
        if n == _PING_SIZE and ptype == _PT_PING and data[0x10] == 0x00:
            if self._civ_fenced(addr, sender_id) and self._fence_blocks_pings:
                return  # post-reboot: stale client until a fresh OpenClose(open)
            if time.monotonic() < self._keepalive_silent_until:
                return  # keepalive_silence window: receive but never reply
            reply = self._handshake_reply(data, ptype, sender_id)
            assert reply is not None  # matched above
            self._send(proto, reply, addr, "civ")
            return

        # OpenClose (0x16 bytes)
        #
        # Real radios typically begin streaming CI-V data soon after an OpenClose(open)
        # which makes the client "radio_ready" quickly. Our tests use startup readiness
        # checks (radio_ready), so we emit a tiny unsolicited CI-V frame on open to mark
        # the stream as active for mock-based integration tests.
        if n == 0x16:
            tracker = self._civ_gap.get((addr, sender_id))
            event: dict[str, object] = {
                "time": self.clock(),
                "addr": addr,
                "sender_id": sender_id,
                "receiver_id": struct.unpack_from("<I", data, 12)[0],
                "seq": seq,
                "ptype": ptype,
                "operation": data[0x15],
                "packet": data.hex(" "),
                "server_ports": (self.control_port, self.civ_port),
                "last_login": self._last_login,
                "owner_before": (self._civ_owner_addr, self._civ_owner_id),
                "scope_open_before": self._scope_owner_open,
                "fenced": self._fence_civ_until_open,
                "allowed_login": (self._fence_login_ip, self._fence_login_civ_port),
                "next_expected_before": tracker.next_expected if tracker else None,
                "decision": "ignored_unknown_operation",
                "sequence_processed": None,
            }
            self.civ_openclose_history.append(event)
            if data[0x15] == _OPENCLOSE_OPEN:  # open_stream
                self._openclose_open_count += 1
                if self._fence_civ_until_open and not self._fence_open_allowed_for(
                    addr
                ):
                    # After a reboot/drop the fence lifts only for the
                    # client whose fresh login's own conninfo was accepted
                    # (MOR-3315) — a stale client's open gets no stream
                    # unless the accepted client declared port 0, which
                    # falls back to the login's IP alone.
                    event["decision"] = "ignored_fenced_open"
                    event["owner_after"] = (self._civ_owner_addr, self._civ_owner_id)
                    event["scope_open_after"] = self._scope_owner_open
                    return
                if self._civ_stranger(addr):
                    event["decision"] = "ignored_stranger_open"
                    event["owner_after"] = (self._civ_owner_addr, self._civ_owner_id)
                    event["scope_open_after"] = self._scope_owner_open
                    return
                if self._scope_stream and (
                    not self._scope_owner_open
                    or (addr, sender_id) != (self._civ_owner_addr, self._civ_owner_id)
                ):
                    # Every first/new CI-V owner starts silent. A watchdog
                    # re-open from the same owner keeps output and due times.
                    self._scope_end_session()
                self._civ_owner_addr = addr
                self._civ_owner_id = sender_id
                self._civ_stream_open = True
                if self._scope_stream:
                    self._scope_owner_open = True
                event["decision"] = "accepted_open"
                event["owner_after"] = (self._civ_owner_addr, self._civ_owner_id)
                event["scope_open_after"] = self._scope_owner_open
                # The open consumes its header sequence number like any
                # tracked packet (the production client sends it through
                # ``send_tracked``), while sequence tracking itself
                # belongs to the radio session: a re-sent open never
                # restarts it (MOR-3361). A new identity instead inherits
                # the previous session's orphan state when one is kept
                # (MOR-3418 slice G).
                self._seed_tracker_from_orphan((addr, sender_id))
                self._arm_civ_silence_after_open()
                if not self._civ_standby:
                    civ = self._civ_frame(to=0x00, frm=self._radio_addr, cmd=0x00)
                    marker = self._wrap_civ(
                        civ, sender_id, seq_shift=self.civ_tx_seq_jump
                    )
                    if self.open_marker_delay_s > 0:
                        asyncio.get_running_loop().call_later(
                            self.open_marker_delay_s,
                            lambda m=marker, p=proto, a=addr: (
                                self._civ_udp is not None
                                and self._civ_stream_open
                                and self._civ_owner_addr == a
                                and self._send(p, m, a, "civ")
                            ),
                        )
                    else:
                        self._send(proto, marker, addr, "civ")
                key = (addr, sender_id)
                processed = self._civ_gap_gate(
                    key, "openclose", data, addr, sender_id, seq, proto
                )
                event["sequence_processed"] = processed
                if processed:
                    # The drain runs in standby too: it consumes held
                    # packets without processing them (see
                    # ``_civ_gap_drain``) — only the marker above is
                    # suppressed.
                    self._civ_gap_drain(key, proto)
            elif data[0x15] == _OPENCLOSE_CLOSE:  # graceful data-port close
                if (addr, sender_id) == (
                    self._civ_owner_addr,
                    self._civ_owner_id,
                ):
                    self._scope_end_session()
                    self._civ_stream_open = False
                    event["decision"] = "accepted_close"
                else:
                    event["decision"] = "ignored_foreign_close"
                event["owner_after"] = (self._civ_owner_addr, self._civ_owner_id)
                event["scope_open_after"] = self._scope_owner_open
                # The CI-V stream owner's OpenClose(close) frees the single
                # held session immediately and ends its token epoch — the
                # only retirement under the production logout order (close,
                # then token-remove and disconnect, which find no owner and
                # are no-ops). The stream owner is the CI-V identity whose
                # OpenClose(open) was accepted for the held session — the
                # production client sends OpenClose from its CI-V socket,
                # never from the control socket that owns the session. A
                # close from any other CI-V identity is a no-op, like a
                # foreign token-remove: it neither frees nor retires.
                # Tracking outlives the close: it ends only with a new
                # session, drop_session or reboot (MOR-3361).
                if (
                    self.single_owner
                    and self._owner is not None
                    and (addr, sender_id) == (self._civ_owner_addr, self._civ_owner_id)
                ):
                    self._release_session("openclose_close")
                    self._retire_token()
                # The close is still a tracked packet: its number goes
                # through the gate (held and released in order like any
                # other), without any stream marker. The drain runs in
                # standby too (consume without processing).
                key = (addr, sender_id)
                processed = self._civ_gap_gate(
                    key, "openclose", data, addr, sender_id, seq, proto
                )
                event["sequence_processed"] = processed
                if processed:
                    self._civ_gap_drain(key, proto)
            return

        # Disconnect. A client can leave without OpenClose(close); the radio
        # still stops sending to it (MOR-7078).
        if n == _HEADER_SIZE and ptype == _PT_DISCONNECT:
            if (addr, sender_id) == (self._civ_owner_addr, self._civ_owner_id):
                self._scope_end_session()
                self._civ_stream_open = False
            return

        # Idle keepalive (0x10 type-0): tracked for gap purposes, never
        # answered — like the recorded radio, which keeps its own cadence.
        # The drain runs in standby too (consume without processing).
        if n == _HEADER_SIZE and ptype == _PT_DATA:
            if self._civ_gap_gate(
                (addr, sender_id), "idle", data, addr, sender_id, seq, proto
            ):
                self._civ_gap_drain((addr, sender_id), proto)
            return

        # CI-V data (DATA type, larger than header)
        if ptype == _PT_DATA and n > _CIV_HEADER_SIZE:
            if self._civ_fenced(addr, sender_id):
                return  # post-reboot: stale client until a fresh OpenClose(open)
            key = (addr, sender_id)
            if self._civ_gap_gate(key, "data", data, addr, sender_id, seq, proto):
                # The LAN CI-V echo and the reply go out only when the
                # request is actually processed — held packets stay silent
                # until the fill releases them in sequence order. In
                # standby nothing is processed, but the drain still
                # consumes held packets (without echo or reply), so
                # resuming is clean.
                if not self._civ_standby:
                    self._handle_civ_data(data, addr, sender_id, proto)
                self._civ_gap_drain(key, proto)

    def _handle_civ_data(
        self,
        data: bytes,
        addr: tuple[str, int],
        sender_id: int,
        proto: _MockProtocol,
    ) -> None:
        """Parse CI-V frame from a DATA packet and generate a response."""
        datalen = struct.unpack_from("<H", data, 0x11)[0]
        end = _CIV_HEADER_SIZE + datalen
        if end > len(data):
            return
        civ = data[_CIV_HEADER_SIZE:end]

        if len(civ) < 6:
            return
        if civ[:2] != _CIV_PREAMBLE:
            return
        if civ[-1:] != _CIV_TERM:
            return

        to_addr = civ[2]
        from_addr = civ[3]
        cmd = civ[4]
        payload = civ[5:-1]

        # Only handle commands addressed to this radio
        if to_addr != self._radio_addr:
            return

        if self.capture_civ_frames:
            self.civ_frames_received.append(bytes(civ))
            self.civ_frames_received_at.append(time.monotonic())

        if self.lan_civ_echo:
            # Recorded IC-7610 LAN behaviour: the request CI-V frame comes
            # back byte-identical immediately before the reply — including
            # requests answered with NAK (``civ_pairs.jsonl`` records CI-V
            # frames only), numbered in the radio's own sequence like the
            # reply after it (``retransmit_gaps.jsonl``: echo r2c 351, reply
            # 352). Through the same outbound funnel as the reply, so a
            # fault plan sees both packets.
            self._send(proto, self._wrap_civ(bytes(civ), sender_id), addr, "civ")

        if (
            self._scope_stream
            and cmd == 0x27
            and (
                not self._scope_owner_open
                or (addr, sender_id) != (self._civ_owner_addr, self._civ_owner_id)
            )
        ):
            # A foreign or pre-open client cannot turn on waves for the
            # current owner. Keep the LAN echo, then refuse its scope write.
            response_civ = self._civ_nak(from_addr, self._radio_addr)
        else:
            response_civ = self._dispatch_civ(cmd, payload, from_addr)
        if response_civ is not None:
            self._send(proto, self._wrap_civ(response_civ, sender_id), addr, "civ")

    # ------------------------------------------------------------------
    # CI-V sequence-gap tracking (recorded IC-7610 behaviour)
    # ------------------------------------------------------------------

    def _civ_gap_ensure(self, key: tuple[tuple[str, int], int]) -> None:
        """Ensure a gap tracker exists for one CI-V client (OpenClose(open)).

        Never wipes an existing tracker: a re-sent open within the same
        radio session keeps the numbering (MOR-3361). The open itself is
        the first tracked packet: its header sequence number is consumed
        by :meth:`_civ_gap_gate` like any other tracked number.
        """
        if key in self._civ_gap:
            return
        self._civ_gap[key] = _CivGapState(key[0], key[1])
        if len(self._civ_gap) > 32:
            # Bound memory: drop owners with nothing outstanding, oldest first.
            for old in list(self._civ_gap):
                if (
                    old != key
                    and not self._civ_gap[old].missing
                    and not self._civ_gap[old].held
                ):
                    del self._civ_gap[old]
                if len(self._civ_gap) <= 32:
                    break

    def _civ_gap_gate(
        self,
        key: tuple[tuple[str, int], int],
        kind: str,
        data: bytes,
        addr: tuple[str, int],
        sender_id: int,
        seq: int,
        proto: _MockProtocol,
    ) -> bool:
        """Decide whether a tracked packet is processed now.

        Returns True when the caller should process the packet (and then
        drain held packets via :meth:`_civ_gap_drain`). A packet ahead of
        the expected number is held: the numbers in between become missing
        when the gap opens (a still-held number is never re-marked), and a
        held packet draws one retransmit-request round unless the previous
        round is less than 0.075 s old. A packet carrying a missing number
        fills it — including the last one, which drains the held packets
        in sequence order whatever the fill order. A number at or below
        the last processed one is ignored
        — no echo, no reply — whether or not a gap is open (recorded real
        IC-7610, MOR-3361: after a re-sent OpenClose the radio answers
        again only once the client's new numbering passes the last
        processed number). ``kind`` is ``"idle"``, ``"openclose"`` or
        ``"data"``; only ``"data"`` held packets produce replies on drain.
        """
        tracker = self._civ_gap.get(key)
        if tracker is None:
            return True  # stream never opened: pre-gap behaviour
        expected = tracker.next_expected
        if expected is None:
            tracker.next_expected = (seq + 1) & 0xFFFF
            return True
        if (
            tracker.inherited
            and not tracker.inherited_armed
            and tracker.inherited_frontier is not None
            and 1 <= ((seq - tracker.inherited_frontier) & 0xFFFF) <= 0x7FFF
        ):
            # First packet past the inherited frontier (MOR-3418 fix1,
            # recorded w50 b): from here the loop rounds may ask for the
            # inherited gap. Packets at/behind the frontier never arm.
            tracker.inherited_armed = True
        delta = (seq - expected) & 0xFFFF
        if delta == 0:
            # In order — or the fill of the expected number itself.
            tracker.missing.discard(seq)
            tracker.unanswered_rounds.pop(seq, None)
            tracker.next_expected = (expected + 1) & 0xFFFF
            return True
        if 1 <= delta <= 0x7FFF:
            if tracker.missing:
                # Gap already open: hold for later in-order processing. A
                # missing number arriving ahead of the expected one still
                # fills (recorded gap_filled_by_idle: 133 accepted while
                # 131 was expected). The missing set does NOT grow, and a
                # held or already received number is never re-marked as
                # missing: the recorded radio keeps requesting the original
                # gap while later packets arrive (gap_filled_by_idle stays
                # ``[[131, 133]]`` through 134..178).
                is_fill = seq in tracker.missing
                if (
                    is_fill
                    and tracker.inherited
                    and self.civ_inherited_fills_per_round > 0
                    and tracker.fills_this_round >= self.civ_inherited_fills_per_round
                ):
                    # Over budget (MOR-3418 w50 b): drop; the loop re-asks.
                    return False
                tracker.missing.discard(seq)
                if is_fill:
                    tracker.fills_this_round += 1
                    tracker.unanswered_rounds.pop(seq, None)
            else:
                for off in range(delta):
                    opened = (expected + off) & 0xFFFF
                    if opened not in tracker.held:
                        tracker.missing.add(opened)
            if seq not in tracker.held:
                tracker.held[seq] = (kind, data, addr, sender_id)
            if tracker.missing:
                # Still missing numbers — the gap just opened, stayed open
                # or narrowed: answer this tracked packet with one request
                # round, unless the previous round is less than 0.075 s old
                # (recorded rounds never come closer than 77 ms; row 143
                # @1.005 draws no round 3 ms after one). The 0.1 s loop
                # stays as the fallback for a silent client.
                if self._civ_round_due(tracker, _CIV_GAP_ROUND_MIN_SPACING_S):
                    self._civ_gap_send_round(tracker, proto)
            else:
                # The last missing number arrived ahead of the expected
                # one: release everything held, in sequence order.
                self._civ_gap_drain(key, proto)
            return False
        # Behind the frontier: already processed, so ignored — no echo, no
        # reply (MOR-3361). A missing number can never arrive from behind:
        # every member of ``missing`` is ahead of ``next_expected`` (added
        # there by the branch above, removed only by a fill), so the
        # above branches already handled every number the tracker waits
        # for.
        return False

    def _civ_gap_drain(
        self, key: tuple[tuple[str, int], int], proto: _MockProtocol | None
    ) -> None:
        """Process held packets in sequence order once nothing is missing.

        In standby the drain still consumes held packets — popping them and
        advancing past them — but processes nothing (no ``_handle_civ_data``:
        no echo, no reply). Packets held during standby are never answered,
        so the first packet after standby resumes in order with no
        retransmit request.
        """
        tracker = self._civ_gap.get(key)
        if tracker is None or tracker.missing:
            return
        if proto is None:
            proto = self._civ_proto
        standby = self._civ_standby
        while tracker.next_expected in tracker.held:
            expected = tracker.next_expected
            kind, data, addr, sender_id = tracker.held.pop(expected)
            tracker.next_expected = (expected + 1) & 0xFFFF
            if kind == "data" and proto is not None and not standby:
                self._handle_civ_data(data, addr, sender_id, proto)

    def _civ_gap_request(self, tracker: _CivGapState) -> bytes:
        """Build one retransmit-request packet for the current missing set.

        The single form (0x10-byte type-0x01, header seq = the missing
        number) when exactly one number is missing, otherwise one ranges
        packet (header seq 0, then little-endian u16 ``[first, last]``
        pairs, inclusive, one per contiguous missing run).
        """
        if len(tracker.missing) == 1:
            (only,) = tracker.missing
            return self._ctrl_pkt(_PT_CONTROL, only, tracker.sender_id)
        runs = _missing_runs(tracker.missing)
        pkt = bytearray(_HEADER_SIZE + 4 * len(runs))
        struct.pack_into("<I", pkt, 0x00, len(pkt))
        struct.pack_into("<H", pkt, 0x04, _PT_CONTROL)
        struct.pack_into("<H", pkt, 0x06, 0)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, tracker.sender_id)
        off = _HEADER_SIZE
        for first, last in runs:
            struct.pack_into("<HH", pkt, off, first, last)
            off += 4
        return bytes(pkt)

    def _civ_round_due(self, tracker: _CivGapState, spacing: float) -> bool:
        """Whether the tracker's last round is at least ``spacing`` old.

        Judged against the deadline ``last_round_at + spacing`` on the pacing
        clock (:attr:`clock`), never through the difference
        ``now - last_round_at``. A repeat tick of :meth:`_civ_gap_loop` fires
        once the event loop's own time reaches the deadline its timer
        computed (``loop.time() + spacing``, this same float expression). On
        a virtual loop ``now`` is exactly that deadline, and the difference
        taken there rounds below ``spacing`` for whole binades of clock
        offsets (every uptime of ``2**18..2**20`` and ``2**22..2**24``
        seconds): the tick after every round then read "not 0.1 s yet" and
        the loop fell to one round per 0.2 s (MOR-5231). The wall clock
        never lands on the boundary (a tick fires microseconds late), which
        is why only the virtual clock showed it.
        """
        last = tracker.last_round_at
        return last is None or self.clock() >= last + spacing

    def _civ_gap_send_round(
        self, tracker: _CivGapState, proto: _MockProtocol | None
    ) -> None:
        """Send the current retransmit request twice to one gapped owner."""
        if self._civ_standby:
            return  # standby: track, never ask — the 0.1 s loop retries later
        if proto is None:
            proto = self._civ_proto
        if proto is None:
            return
        tracker.last_round_at = self.clock()
        self.civ_retransmit_request_log.append(
            (tracker.last_round_at, tuple(_missing_runs(tracker.missing)))
        )
        pkt = self._civ_gap_request(tracker)
        for _ in range(2):
            # Through the same outbound funnel as replies, so a fault plan
            # sees the requests like any other radio-to-client packet.
            self._send(proto, pkt, tracker.addr, "civ")
            self.civ_retransmit_requests += 1

    async def _civ_gap_loop(self) -> None:
        """Repeat the retransmit request twice every 0.1 s per gapped owner.

        A fallback for a silent client: a round goes out only when the
        previous round (packet-triggered or not) is at least 0.1 s old.
        The tick is a timer on the event loop's own time (``asyncio.sleep``)
        and the round decision reads the pacing clock (:attr:`clock`)
        against a deadline (:meth:`_civ_round_due`), the same expression
        the timer computed: on a virtual loop both are one clock.
        An inherited tracker whose client sent nothing past the inherited
        frontier yet stays silent (MOR-3418 fix1, recorded w50 a).
        Each tick is also the pacing window of an inherited tracker: its
        per-round fill budget resets, and missing numbers with no accepted
        fill for ``civ_inherited_drop_unanswered_rounds`` ticks are dropped
        (one inherited-state capture, MOR-3418 w50 b).
        """
        try:
            while True:
                await asyncio.sleep(_CIV_GAP_RETRANSMIT_PERIOD_S)
                proto = self._civ_proto
                if proto is None:
                    continue
                for tracker in list(self._civ_gap.values()):
                    if tracker.inherited and not tracker.inherited_armed:
                        # No packet past the inherited frontier yet: stay
                        # silent — no fill-budget reset, no drop counting,
                        # no round.
                        continue
                    if tracker.inherited:
                        tracker.fills_this_round = 0
                        drop_after = self.civ_inherited_drop_unanswered_rounds
                        if drop_after > 0 and tracker.missing:
                            counts = tracker.unanswered_rounds
                            for num in tracker.missing:
                                counts[num] = counts.get(num, 0) + 1
                            dropped = {
                                num
                                for num in tracker.missing
                                if counts[num] >= drop_after
                            }
                            if dropped:
                                tracker.missing.difference_update(dropped)
                            for num in list(counts):
                                if num not in tracker.missing:
                                    del counts[num]
                    if tracker.missing and self._civ_round_due(
                        tracker, _CIV_GAP_RETRANSMIT_PERIOD_S
                    ):
                        self._civ_gap_send_round(tracker, proto)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Mock: CI-V gap loop error")

    # ------------------------------------------------------------------
    # Autonomous state + unsolicited CI-V streaming
    # ------------------------------------------------------------------

    async def _unsolicited_loop(self) -> None:
        """Emit unsolicited (transceive-style) CI-V frames on a cadence.

        Drifts the frequency and pushes an unsolicited 0x00 (freq report) frame
        to the last CI-V client, modelling a radio that streams data on its own.
        Suppressed while ``stall_for`` is active so the data watchdog can trip.
        """
        try:
            while True:
                await asyncio.sleep(self.unsolicited_interval_s)
                if self._civ_udp is None:
                    continue
                if time.monotonic() < self._stall_until:
                    continue  # stalled: deliberately starve the watchdog
                if time.monotonic() < self._down_until:
                    continue  # rebooted: the radio is "powered off"
                addr = self._civ_owner_addr
                if addr is None or not self._civ_stream_open:
                    continue
                # Drift state and broadcast a freq report (transceive style).
                self._frequency += 10
                civ = self._civ_frame(
                    to=0x00,
                    frm=self._radio_addr,
                    cmd=_CMD_FREQ_TRANSCEIVE,
                    data=bcd_encode(self._frequency),
                )
                pkt = self._wrap_civ(civ, self._civ_owner_id)
                if self.drop_rate > 0.0 and self._rng.random() < self.drop_rate:
                    continue
                if self._civ_proto is not None:
                    # Through the same funnel as replies: the fault plan's
                    # civ/to_client rule also applies to autonomous frames.
                    self._send(self._civ_proto, pkt, addr, "civ")
                    self.unsolicited_sent += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Mock: unsolicited CI-V loop error")

    # ------------------------------------------------------------------
    # CI-V command dispatcher
    # ------------------------------------------------------------------

    def _dispatch_civ(self, cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        """Build a CI-V response frame for the given command.

        Answer order: the opt-in refusal hook (:attr:`refused_civ_commands`)
        NAKs first and is never overridden by the recorded table; a native
        ``None`` (a controller's own ACK/NAK frame) is terminal and never
        answered; a native handler's data/ACK answer is kept unless it is a
        NAK; a native NAK falls to ``recorded_answers.answer`` with the
        request frame rebuilt from the parsed parts — except a NAK the span
        model explicitly rejected (wrong SET length or receiver), which
        stays NAK so the reply agrees with the unchanged state; a miss (or
        no table mounted) keeps the NAK.
        """
        to = from_addr  # respond to whoever sent
        frm = self._radio_addr

        # Refusal hook first: a matched (cmd, sub) is answered with a bare
        # NAK before any handler runs, so no state effect applies.
        if self.refused_civ_commands and self._civ_refused(cmd, payload):
            self.refused_count += 1
            return self._civ_nak(to, frm)

        # Ignored-commands hook (MOR-4436): a matched frame is confirmed
        # exactly as an applied write would be — the FB below flows
        # through the ``write_confirmation`` choke, so the confirmation
        # is an echo in ``"echo"`` mode — while no handler runs, so no
        # state changes.
        if self.ignored_civ_commands and self._civ_ignored(cmd, payload):
            self.ignored_count += 1
            reply: bytes | None = self._civ_ack(to, frm)
        else:
            native = self._dispatch_civ_native(cmd, payload, from_addr)
            if native is None or native[4] != _CMD_NAK:
                reply = native
            elif self._span_claims_terminal(cmd, payload):
                # The span model claimed this request and rejected it
                # (wrong SET length, wrong receiver): keep its NAK.
                # Falling through would let the table's writable 27 15
                # 00 row ACK a SET the state refused, so reply and state
                # would disagree.
                reply = native
            else:
                recorded = (
                    self.recorded_answers.lookup(
                        self._civ_frame(frm, to, cmd, data=payload)
                    )
                    if self.recorded_answers is not None
                    else None
                )
                # None: the recording never saw it, keep the native NAK;
                # otherwise its reply, or no reply for recorded silence.
                reply = native if recorded is None else recorded.reply
        if (
            self._write_confirmation == "echo"
            and reply is not None
            and reply[4] == _CMD_ACK
        ):
            # Echo-only confirmation: answer the SET with its own frame,
            # radio to controller; state changes above still apply. (The
            # LAN echo is a raw bounce that keeps the request's
            # controller-to-radio addresses, so the client drops it.)
            # The choice applies after the native-or-recorded reply is
            # picked, so a recorded-answer FB becomes the addressed echo
            # of the SET rather than a bare FB.
            return self._civ_frame(to, frm, cmd, data=payload)
        return reply

    def _selector_is_selected(self, selector: int) -> bool:
        """Whether a ``25``/``26`` selector byte addresses the selected VFO."""
        if self._main_sub_selectors:
            return selector == self._selected_receiver
        if self._absolute_vfo_selectors:
            return ("A" if selector == 0x00 else "B") == self._selected_vfo_letter
        return selector == 0x00

    def _swap_selected_unselected(self) -> None:
        """Exchange the selected and unselected receiver/VFO state pairs."""
        self._frequency, self._unselected_frequency = (
            self._unselected_frequency,
            self._frequency,
        )
        self._mode, self._unselected_mode = (
            self._unselected_mode,
            self._mode,
        )
        self._data_mode, self._unselected_data_mode = (
            self._unselected_data_mode,
            self._data_mode,
        )
        self._filter, self._unselected_filter = (
            self._unselected_filter,
            self._filter,
        )

    def _dispatch_civ_native(
        self, cmd: int, payload: bytes, from_addr: int
    ) -> bytes | None:
        """The modelled CI-V handlers; a NAK reply means "no native answer"."""
        to = from_addr  # respond to whoever sent
        frm = self._radio_addr

        # --- Command29 wrapper (ATT / PREAMP / DIGI-SEL) ---
        if cmd == _CMD_CMD29:
            if len(payload) < 2:
                return self._civ_nak(to, frm)
            receiver = payload[0]
            real_cmd = payload[1]
            inner = payload[2:]
            return self._dispatch_cmd29(real_cmd, inner, from_addr, receiver)

        # --- Frequency ---
        if cmd == _CMD_FREQ_GET:  # 0x03 get
            return self._civ_frame(
                to, frm, _CMD_FREQ_GET, data=bcd_encode(self._frequency)
            )

        if cmd == _CMD_FREQ_SET:  # 0x05 set
            if len(payload) == 5:
                self._frequency = bcd_decode(payload)
            return self._civ_ack(to, frm)

        # --- Mode ---
        if cmd == _CMD_MODE_GET:  # 0x04 get
            return self._civ_frame(
                to, frm, _CMD_MODE_GET, data=bytes([self._mode, self._filter])
            )

        if cmd == _CMD_MODE_SET:  # 0x06 set
            if payload:
                self._mode = payload[0]
                if len(payload) > 1:
                    self._filter = payload[1]
            return self._civ_ack(to, frm)

        # --- Level (0x14) ---
        if cmd == _CMD_LEVEL:
            if not payload:
                return self._civ_nak(to, frm)
            sub = payload[0]
            rest = payload[1:]
            if sub == _SUB_RF_POWER:  # 0x0A RF power
                if rest:  # set
                    self._power = _bcd_decode_value(rest)
                    return self._civ_ack(to, frm)
                else:  # get
                    return self._civ_frame(
                        to,
                        frm,
                        _CMD_LEVEL,
                        sub=_SUB_RF_POWER,
                        data=_level_bcd_encode(self._power),
                    )
            if sub == _SUB_SQUELCH:  # 0x03 squelch level (single receiver)
                if rest:  # set
                    self._squelch = _bcd_decode_value(rest)
                    return self._civ_ack(to, frm)
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_LEVEL,
                    sub=_SUB_SQUELCH,
                    data=_level_bcd_encode(self._squelch),
                )
            return self._civ_nak(to, frm)

        # --- Meter (0x15) ---
        if cmd == _CMD_METER:
            if not payload:
                return self._civ_nak(to, frm)
            sub = payload[0]
            if sub == _SUB_S_METER:  # 0x02
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_METER,
                    sub=_SUB_S_METER,
                    data=_level_bcd_encode(self._s_meter),
                )
            if sub == _SUB_SWR_METER:  # 0x12
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_METER,
                    sub=_SUB_SWR_METER,
                    data=_level_bcd_encode(self._swr),
                )
            if sub == _SUB_ALC_METER:  # 0x13
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_METER,
                    sub=_SUB_ALC_METER,
                    data=_level_bcd_encode(self._alc),
                )
            return self._civ_nak(to, frm)

        # --- Split (0x0F) — recorded rx_write_restore window: a bare GET
        # answers "0F <state>"; SET 00/01 ACKs and flips the state. The
        # repeater-shift codes 0x10-0x12 share this command byte (MOR-2930)
        # but have no recorded row: they keep today's NAK rather than an
        # invented answer. Every Icom profile declares get/set_split.
        if cmd == _CMD_SPLIT:
            if not payload:  # GET
                state = 0x01 if self._split_on else 0x00
                return self._civ_frame(to, frm, _CMD_SPLIT, data=bytes([state]))
            if payload in (b"\x00", b"\x01"):  # SET
                self._split_on = payload[0] == 0x01
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Transceiver ID (0x19 0x00) — the connect-time identity read ---
        if cmd == 0x19 and payload == b"\x00":
            return self._civ_frame(to, frm, 0x19, sub=0x00, data=self.model_id)

        # --- Selected/Unselected receiver frequency (0x25) ---
        # Payload's first byte is the receiver selector (00=selected,
        # 01=unselected) — a data byte, not a sub-command: 0x25 does not
        # carry one (commands/_frame.py: command_carries_sub), so the GET is
        # one byte and the SET is selector + 5-byte BCD.
        if cmd == _CMD_SELECTED_FREQ:
            if len(payload) == 1 and payload[0] in (0x00, 0x01):  # GET
                selector = payload[0]
                freq = (
                    self._frequency
                    if self._selector_is_selected(selector)
                    else self._unselected_frequency
                )
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_SELECTED_FREQ,
                    data=bytes([selector]) + bcd_encode(freq),
                )
            if len(payload) == 6 and payload[0] in (0x00, 0x01):  # SET
                freq = bcd_decode(payload[1:6])
                if self._selector_is_selected(payload[0]):
                    self._frequency = freq  # shared with 0x03/0x05
                else:
                    self._unselected_frequency = freq
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Selected/Unselected receiver mode (0x26) ---
        # GET replies carry receiver, mode, DATA-mode flag, filter — the
        # layout commands/freq.py: parse_selected_mode_response reads. The
        # selected state is shared with 0x04/0x06 (plus the DATA-mode flag,
        # which 0x06 does not carry).
        if cmd == _CMD_SELECTED_MODE:
            if len(payload) == 1 and payload[0] in (0x00, 0x01):  # GET
                selector = payload[0]
                if self._selector_is_selected(selector):
                    body = bytes([self._mode, self._data_mode, self._filter])
                else:
                    body = bytes(
                        [
                            self._unselected_mode,
                            self._unselected_data_mode,
                            self._unselected_filter,
                        ]
                    )
                return self._civ_frame(
                    to, frm, _CMD_SELECTED_MODE, data=bytes([selector]) + body
                )
            if len(payload) == 4 and payload[0] in (0x00, 0x01):  # SET
                mode, data_mode, filt = payload[1], payload[2], payload[3]
                # MOR-4036: DATA cannot be carried into a mode outside the
                # declared data-capable set — refuse before any mutation.
                if (
                    self._data_capable_modes is not None
                    and data_mode
                    and mode not in self._data_capable_modes
                ):
                    return self._civ_nak(to, frm)
                if self._selector_is_selected(payload[0]):
                    self._mode = mode  # shared with 0x04/0x06
                    self._data_mode = data_mode
                    self._filter = filt
                else:
                    self._unselected_mode = mode
                    self._unselected_data_mode = data_mode
                    self._unselected_filter = filt
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Receiver select (0x07 D0/D1/D2, recorded vfo_select window) ---
        # D0 selects MAIN, D1 selects SUB (ACK either way; re-selecting the
        # current receiver swaps nothing), bare D2 reads the selection.
        if cmd == _CMD_VFO_SELECT and self._dual_receiver:
            if len(payload) == 1 and payload[0] in (0xD0, 0xD1):
                target = payload[0] - 0xD0  # D0 -> MAIN (0), D1 -> SUB (1)
                if target != self._selected_receiver:
                    self._swap_selected_unselected()
                    self._selected_receiver = target
                return self._civ_ack(to, frm)
        # --- VFO A/B select (0x07 00/01) on the selected receiver ---
        # Single-receiver "VFO A/B" radios (IC-705, IC-7300) take the letter
        # form: selecting the idle letter swaps the selected/unselected pair
        # (same exchange as a receiver re-select), selecting the current
        # letter is an idempotent ACK. Core's connection policy
        # (``RadioPoller.select_vfo_a_on_connect``) sends 0x07 0x00 at
        # connect to bind the A/B identity; a NAK here leaves
        # ``main.activeSlot`` unobserved and the passband tuple unprovable.
        if (
            self._vfo_ab
            and cmd == _CMD_VFO_SELECT
            and len(payload) == 1
            and payload[0] in (0x00, 0x01)
        ):
            target_letter = "A" if payload[0] == 0x00 else "B"
            if target_letter != self._selected_vfo_letter:
                self._swap_selected_unselected()
                self._selected_vfo_letter = target_letter
            return self._civ_ack(to, frm)
        # The bare D2 read is answered with or without ``dual_receiver``: a
        # dual-receiver radio always reports its selection, and Core refuses
        # receiver-scoped plain commands until it has (MOR-3591). Without
        # ``dual_receiver`` nothing ever selects SUB, so it reads MAIN (00).
        if cmd == _CMD_VFO_SELECT and payload == b"\xd2":
            return self._civ_frame(
                to,
                frm,
                _CMD_VFO_SELECT,
                data=bytes((0xD2, self._selected_receiver)),
            )

        # --- 0x1A 05 menu items ---
        if cmd == _CMD_CTL_MEM_MENU and payload[:1] == b"\x05":
            rest = payload[1:]
            if len(rest) >= 2 and rest[:2] in self._ctl_mem_menu:
                item = rest[:2]
                width = self._ctl_mem_menu_items[item][1]
                if len(rest) == 2:  # GET: item echo + BCD value, item width
                    value = self._ctl_mem_menu[item]
                    encoded = (
                        bytes([_bcd_byte(value)])
                        if width == 1
                        else _level_bcd_encode(value)
                    )
                    return self._civ_frame(
                        to,
                        frm,
                        _CMD_CTL_MEM_MENU,
                        sub=0x05,
                        data=item + encoded,
                    )
                if len(rest) == 2 + width:  # SET: BCD value bytes, item width
                    self._ctl_mem_menu[item] = _bcd_decode_value(rest[2:])
                    return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- 0x1A 06 DATA mode (the selected receiver's 0x26 DATA flag) ---
        # Documented full form (IC-7610 CI-V Reference Guide): SET carries
        # DATA 0-3 plus filter 1-3, with DATA 00 paired to filter 00 only
        # (manual footnote); GET answers DATA then filter — 00 00 while
        # DATA is OFF, and DATA OFF never zeroes the physical filter that
        # 0x26/0x04 keep reporting. ``DD 01-03 FF 01-03`` sets both fields;
        # ``00 00`` clears DATA and preserves the filter. Repo-compatible
        # short form (the ``set_data_mode`` builder): one DATA value 0-3,
        # filter preserved. Other lengths, values or pairings NAK before
        # any mutation; no write touches mode, frequency or the unselected
        # receiver, and the DATA flag is the byte 0x26 selector 00 reports,
        # so 07 D0/D1 selection keeps MAIN/SUB isolated (the swap in the
        # 0x07 handler owns the mapping).
        # MOR-4036: with ``data_capable_modes`` set, a DATA-on write while
        # the current mode cannot carry DATA is NAKed before any mutation
        # (the bench IC-705 refuses CW+DATA).
        if cmd == _CMD_CTL_MEM_MENU and payload[:1] == b"\x06":
            rest = payload[1:]
            if not rest:  # GET: DATA plus filter (00 00 while DATA is OFF)
                filt = self._filter if self._data_mode else 0x00
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_CTL_MEM_MENU,
                    sub=0x06,
                    data=bytes([self._data_mode, filt]),
                )
            if (
                self._data_capable_modes is not None
                and rest[0]
                and self._mode not in self._data_capable_modes
            ):
                return self._civ_nak(to, frm)
            if len(rest) == 1 and rest[0] <= 0x03:  # short SET: DATA 0-3
                self._data_mode = rest[0]
                return self._civ_ack(to, frm)
            if (
                len(rest) == 2 and 0x01 <= rest[0] <= 0x03 and 0x01 <= rest[1] <= 0x03
            ):  # full SET: DATA 1-3 with filter 1-3
                self._data_mode = rest[0]
                self._filter = rest[1]
                return self._civ_ack(to, frm)
            if len(rest) == 2 and rest == b"\x00\x00":  # full SET: DATA OFF
                self._data_mode = 0x00
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Antenna selection (0x12), opt-in via antenna_select ---
        # A bare read answers the selected antenna plus that connector's
        # RX-ANT byte (``12 <00|01> <00|01>``, the hamlib icom_get_ant
        # form); ``12 <ant> <rx>`` selects and answers FB. Anything else
        # NAKs with no state change. Without the flag the command keeps
        # the unknown-command NAK fallthrough below.
        if cmd == 0x12 and self._antenna_select:
            if not payload:
                selected = self._antenna_selected
                return self._civ_frame(
                    to, frm, 0x12, data=bytes((selected, self._antenna_rx[selected]))
                )
            if (
                len(payload) == 2
                and payload[0] in (0x00, 0x01)
                and payload[1] in (0x00, 0x01)
            ):
                self._antenna_selected = payload[0]
                self._antenna_rx[payload[0]] = payload[1]
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- PTT / Transceiver status (0x1C) ---
        if cmd == _CMD_PTT:
            if not payload:
                return self._civ_nak(to, frm)
            sub = payload[0]
            rest = payload[1:]
            if sub == _SUB_PTT and not rest:  # 0x00 GET only
                # The managed-TX arming probe (MOR-1016) reads PTT once,
                # unmanaged, before any port is captured — and
                # ``request_fresh_ptt`` reads it again right after capture to
                # seed the authoritative observation. Always answer PTT OFF so
                # a rig that can in fact be supervised is recognised as such
                # (MOR-1217); a SET or an unrecognised sub-command NAKs, same
                # as an unimplemented command. With ``stateful_ptt`` the GET
                # instead answers the current simulated state (MOR-3251).
                state = 0x01 if self._ptt_state else 0x00
                return self._civ_frame(
                    to, frm, _CMD_PTT, sub=_SUB_PTT, data=bytes([state])
                )
            if sub == _SUB_TX_FREQ and not rest and self._transmit_rule is not None:
                keyed = self.vfo(self._transmit_rule.side(self.split_on))
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_PTT,
                    sub=_SUB_TX_FREQ,
                    data=bcd_encode(keyed.frequency_hz),
                )
            if (
                sub == _SUB_TUNER
                and rest in (b"\x00", b"\x01", b"\x02")
                and self.recorded_answers is None
            ):
                # 0x01 tuner/ATU SET off/on/tune. Only the SET is modelled,
                # and only without a recorded personality mounted: the GET
                # (and, on a recorded IC-705, the whole 1C 01 family) keeps
                # the recorded fallthrough — the bench IC-705 refuses it
                # with a bare FA (MOR-4058). A SET the radio accepts is
                # confirmed FB like any applied write.
                self._tuner_status = rest[0]
                return self._civ_ack(to, frm)
            if self._stateful_ptt and sub == _SUB_PTT and rest in (b"\x00", b"\x01"):
                # Opt-in stateful PTT (MOR-3251): SET on/off answers FB and
                # flips the simulated state. Reached only after the
                # sequence-gap gate and behind the LAN echo above, like any
                # other CI-V request.
                self._set_simulated_ptt(rest == b"\x01", wire_set=True)
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # ACK / NAK from client — ignore
        if cmd in (_CMD_ACK, _CMD_NAK):
            return None

        # --- Scope commands (0x27) — recorded forms from scope_control/scope windows ---
        if cmd == 0x27:
            return self._dispatch_scope(payload, from_addr)

        # Unknown command → NAK
        return self._civ_nak(to, frm)

    def _span_claims_terminal(self, cmd: int, payload: bytes) -> bool:
        """Whether the span model claimed and rejected this request.

        When ``span_preset_semantics`` is set, the ``27 15`` span branch of
        :meth:`_dispatch_scope` owns every non-bare ``27 15`` form (GET
        ``27 15 00`` and same-width SETs are answered; anything else NAKs
        before any mutation). Those NAKs are terminal: they must not fall
        through to ``recorded_answers``. Only the bare ``27 15`` keeps
        today's table fallthrough.
        """
        return (
            self.span_preset_semantics is not None
            and cmd == 0x27
            and len(payload) > 1
            and payload[0] == 0x15
        )

    def _dispatch_scope(self, payload: bytes, from_addr: int) -> bytes | None:
        """Handle CI-V 0x27 scope commands per recorded scope_control forms.

        The recorded forms (scope_control window of civ_pairs.jsonl)
        are authoritative for subcommands 10, 11, 12, 13 only.
        Other subcommands fall through to NAK via existing fallback.
        """
        to = from_addr
        frm = self._radio_addr

        if not payload:
            return self._civ_nak(to, frm)

        sub = payload[0]
        rest = payload[1:]

        # --- Subcommand 10 ---
        if sub == 0x10:
            if not rest:  # bare read → return current state
                return self._civ_frame(
                    to, frm, 0x27, data=b"\x10" + bytes([self._scope_10])
                )
            if rest == b"\x01":  # recorded SET → FB, update state
                self._scope_10 = 0x01
                return self._civ_ack(to, frm)
            # unrecorded payloads (e.g., 0x00) → NAK via fallback
            return self._civ_nak(to, frm)

        # --- Subcommand 11 ---
        if sub == 0x11:
            if not rest:  # bare read → return current state
                return self._civ_frame(
                    to, frm, 0x27, data=b"\x11" + bytes([self._scope_11])
                )
            if rest == b"\x01":  # recorded SET → FB, update state
                self._scope_11 = 0x01
                self._scope_retime()
                return self._civ_ack(to, frm)
            if rest == b"\x00":  # recorded SET → FB, update state
                self._scope_11 = 0x00
                self._scope_retime()
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Subcommand 12: scope setting ---
        if sub == 0x12:
            if not rest:  # bare read → return current state
                return self._civ_frame(
                    to, frm, 0x27, data=b"\x12" + bytes([self._scope_12])
                )
            if rest in (b"\x00", b"\x01"):  # SET → FB, update state
                self._scope_12 = rest[0]
                self._scope_retime()
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Subcommand 13: scope setting ---
        if sub == 0x13:
            if not rest:  # bare read → return current state
                return self._civ_frame(
                    to, frm, 0x27, data=b"\x13" + bytes([self._scope_13])
                )
            if rest in (b"\x00", b"\x01"):  # SET → FB, update state
                self._scope_13 = rest[0]
                self._scope_retime()
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # --- Subcommand 15: scope span (opt-in wfview-mode modelling) ---
        # Recorded Xiegu G7250 (MOR-4436): read ``27 15 00`` answers
        # ``27 15 00`` + receiver byte 00 + a 6-byte little-endian BCD
        # value (192000 = the FULL display span); spans are SET with
        # ``27 15 00`` + the same 6 BCD bytes and read back exactly; a
        # bare ``27 15`` got silence. On Icom (recorded IC-7610) the value
        # is 5 BCD bytes and the same half-width the wave carries. Only
        # receiver 00 is answered; anything else (and any SET length but
        # the modelled width — a 5-byte SET to a 6-byte radio is
        # UNRECORDED) NAKs before any mutation.
        if sub == 0x15 and self.span_preset_semantics is not None:
            width = self.scope_span_value_bytes
            if rest == b"\x00":  # GET: receiver + BCD wire value
                return self._civ_frame(
                    to,
                    frm,
                    0x27,
                    data=b"\x15\x00" + bcd_encode(self.scope_span_wire_hz, width=width),
                )
            if len(rest) == 1 + width and rest[:1] == b"\x00":  # SET
                self.scope_span_wire_hz = bcd_decode(rest[1:])
                return self._civ_ack(to, frm)
            return self._civ_nak(to, frm)

        # MAIN scope speed forms present in rx_write_restore. SUB's fast
        # initial speed comes from w55, but no SUB speed SET is modelled.
        if sub == 0x1A and self._scope_stream:
            if rest == b"\x00":
                return self._civ_frame(
                    to, frm, 0x27, data=b"\x1a\x00" + bytes([self._scope_speed[0]])
                )
            if rest in (b"\x00\x00", b"\x00\x01"):
                self._scope_speed[0] = rest[1]
                self._scope_retime(reset=0)
                return self._civ_ack(to, frm)

        # Other subcommands (14-1F): not in this slice; fall through to NAK
        return self._civ_nak(to, frm)

    def _scope_end_session(self) -> None:
        """End output and require another accepted CI-V open before scope writes."""
        if self._scope_stream:
            self._scope_owner_open = False
            self._scope_11 = 0x00
            self._scope_due.clear()

    def _scope_streaming_receivers(self) -> list[int]:
        if (
            not self._scope_stream
            or not self._scope_owner_open
            or self._scope_11 != 0x01
        ):
            return []
        wanted = (0x00, 0x01) if self._scope_13 == 0x01 else (self._scope_12,)
        # A receiver with no loaded waves (a single-receiver personality)
        # never streams, whatever the dual-mode byte says.
        return [
            r
            for r in wanted
            if r in self._scope_templates and self._scope_speed[r] in _SCOPE_GAP_S
        ]

    def _scope_retime(self, reset: int | None = None) -> None:
        """Keep unchanged receivers on phase; start or reset only affected ones."""
        if not self._scope_stream:
            return
        now = self.clock()
        active = self._scope_streaming_receivers()
        for receiver in active:
            if receiver == reset or receiver not in self._scope_due:
                self._scope_due[receiver] = (
                    now + _SCOPE_GAP_S[self._scope_speed[receiver]]
                )
        for receiver in list(self._scope_due):
            if receiver not in active:
                del self._scope_due[receiver]

    def pump_scope_stream(self) -> int:
        """Send at most one recorded wave per due receiver, then resume pacing."""
        if not self._scope_stream:
            return 0
        now = self.clock()
        if self._civ_standby or time.monotonic() < self._stall_until:
            # Existing fault knobs silence unsolicited CI-V. Resume one
            # measured interval from now instead of replaying missed waves.
            for receiver in self._scope_streaming_receivers():
                gap = _SCOPE_GAP_S[self._scope_speed[receiver]]
                self._scope_due[receiver] = now + gap
            return 0
        sent = 0
        for receiver in self._scope_streaming_receivers():
            gap = _SCOPE_GAP_S[self._scope_speed[receiver]]
            due = self._scope_due.get(receiver)
            if due is None:
                self._scope_due[receiver] = now + gap
                continue
            if due > now:
                continue
            if self._civ_proto is not None and self._civ_owner_addr is not None:
                frames = self._scope_templates[receiver]
                index = self._scope_template_index[receiver]
                frame = frames[index % len(frames)]
                if self.span_preset_semantics is not None:
                    # wfview-mode span (MOR-4436): the wave's f2 carries the
                    # wire span — half the full display width for a
                    # "full_width" radio, the wire value itself for
                    # "half_width" (same as the 27 15 value).
                    span = self.scope_span_wire_hz
                    if self.span_preset_semantics == "full_width":
                        span //= 2
                    frame = _retarget_scope_span_wave(frame, span)
                if self._scope_blank_waves:
                    frame = _blank_scope_wave(frame)
                self._scope_template_index[receiver] = index + 1
                self._send(
                    self._civ_proto,
                    self._wrap_civ(frame, self._civ_owner_id),
                    self._civ_owner_addr,
                    "civ",
                )
                sent += 1
            next_due = due + gap
            self._scope_due[receiver] = next_due if next_due > now else now + gap
        return sent

    async def _scope_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_SCOPE_TICK_S)
                self.pump_scope_stream()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Mock: scope stream loop error")

    def _dispatch_cmd29(
        self, real_cmd: int, inner: bytes, from_addr: int, receiver: int
    ) -> bytes | None:
        """Handle a Command29-prefixed CI-V command.

        For GET responses the reply is wrapped back in Command29 so the client
        can match ``our_cmd = 0x29`` in its response scan.
        For SET responses a plain ACK is returned (client matches 0xFB directly).
        """
        to = from_addr
        frm = self._radio_addr

        # ATT (0x11)
        if real_cmd == _CMD_ATT:
            if inner:  # SET — inner[0] is BCD-encoded dB
                raw = inner[0]
                self._attenuator = ((raw >> 4) & 0x0F) * 10 + (raw & 0x0F)
                return self._civ_ack(to, frm)
            # GET — wrap response in Command29
            bcd = _bcd_byte(self._attenuator)
            return self._civ_frame(
                to, frm, _CMD_CMD29, data=bytes([receiver, _CMD_ATT, bcd])
            )

        # PREAMP / DIGI-SEL (0x16)
        if real_cmd == _CMD_PREAMP:
            if not inner:
                return self._civ_nak(to, frm)
            sub = inner[0]
            rest = inner[1:]

            if sub == _SUB_PREAMP_STATUS:  # 0x02
                if rest:  # SET
                    self._preamp = rest[0]
                    return self._civ_ack(to, frm)
                # GET — wrap in Command29
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_CMD29,
                    data=bytes(
                        [receiver, _CMD_PREAMP, _SUB_PREAMP_STATUS, self._preamp]
                    ),
                )

            if sub == _SUB_DIGISEL_STATUS:  # 0x4E
                if rest:  # SET
                    self._digisel = rest[0]
                    return self._civ_ack(to, frm)
                # GET — wrap in Command29
                return self._civ_frame(
                    to,
                    frm,
                    _CMD_CMD29,
                    data=bytes(
                        [receiver, _CMD_PREAMP, _SUB_DIGISEL_STATUS, self._digisel]
                    ),
                )

            return self._civ_nak(to, frm)

        return self._civ_nak(to, frm)

    # ------------------------------------------------------------------
    # CI-V frame builders
    # ------------------------------------------------------------------

    @staticmethod
    def _hook_matches(
        entries: set[tuple[int, int | None]], cmd: int, payload: bytes
    ) -> bool:
        """True when a (cmd, sub) hook set matches this (cmd, payload).

        ``(cmd, None)`` matches every frame with that command byte;
        ``(cmd, sub)`` matches only frames whose first payload byte is
        ``sub`` — the sub-command byte for commands that carry one.
        Shared by the refusal and ignored-commands hooks (MOR-4436).
        """
        if (cmd, None) in entries:
            return True
        return bool(payload) and (cmd, payload[0]) in entries

    def _civ_refused(self, cmd: int, payload: bytes) -> bool:
        """True when the refusal hook matches this (cmd, payload).

        ``(cmd, None)`` refuses every frame with that command byte;
        ``(cmd, sub)`` refuses only frames whose first payload byte is
        ``sub`` — the sub-command byte for commands that carry one.
        """
        return self._hook_matches(self.refused_civ_commands, cmd, payload)

    def _civ_ignored(self, cmd: int, payload: bytes) -> bool:
        """True when the ignored-commands hook matches this (cmd, payload).

        Same ``(cmd, sub|None)`` matching as :meth:`_civ_refused`; a
        matched frame is confirmed without running any handler (MOR-4436).
        A bare ``1C xx`` carries no value, so it is a read and is answered.
        """
        if cmd == _CMD_PTT and len(payload) == 1:
            return False
        return self._hook_matches(self.ignored_civ_commands, cmd, payload)

    def _civ_frame(
        self,
        to: int,
        frm: int,
        cmd: int,
        sub: int | None = None,
        data: bytes | None = None,
    ) -> bytes:
        frame = bytearray(_CIV_PREAMBLE)
        frame.append(to)
        frame.append(frm)
        frame.append(cmd)
        if sub is not None:
            frame.append(sub)
        if data:
            frame.extend(data)
        frame.extend(_CIV_TERM)
        return bytes(frame)

    def _civ_ack(self, to: int, frm: int) -> bytes:
        return self._civ_frame(to, frm, _CMD_ACK)

    def _civ_nak(self, to: int, frm: int) -> bytes:
        return self._civ_frame(to, frm, _CMD_NAK)

    def _wrap_civ(
        self, civ_frame: bytes, client_id: int, *, seq_shift: int = 0
    ) -> bytes:
        """Wrap a CI-V frame in a 0x15-byte DATA header for the CI-V port.

        ``seq_shift`` moves THIS packet's sequence number only (header and
        the echoed big-endian copy at 0x13); the counter advances by one
        regardless. The open marker uses it for ``civ_tx_seq_jump``.
        """
        total = _CIV_HEADER_SIZE + len(civ_frame)
        pkt = bytearray(total)
        seq = (self._civ_seq + seq_shift) & 0xFFFF
        struct.pack_into("<I", pkt, 0x00, total)
        struct.pack_into("<H", pkt, 0x04, _PT_DATA)
        struct.pack_into("<H", pkt, 0x06, seq)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        pkt[0x10] = 0xC1
        struct.pack_into("<H", pkt, 0x11, len(civ_frame))
        struct.pack_into(">H", pkt, 0x13, seq)
        pkt[_CIV_HEADER_SIZE:] = civ_frame
        self._civ_seq = (self._civ_seq + 1) & 0xFFFF
        return bytes(pkt)

    @staticmethod
    def _decode_level_bcd(data: bytes) -> int:
        """Decode a 2-byte BCD level (e.g. b'\\x01\\x28' → 128).

        Kept for test-local ``MockIcomRadio`` subclasses (see
        ``tests/integration/test_dsp_levels_integration.py``); the dispatcher
        itself uses the module-level ``_bcd_decode_value``.
        """
        return _bcd_decode_value(data[:2])

    # ------------------------------------------------------------------
    # Control packet builders
    # ------------------------------------------------------------------

    def _handshake_reply(self, data: bytes, ptype: int, sender_id: int) -> bytes | None:
        """Reply bytes for the transport-handshake packets both ports share.

        Are-You-There → I-Am-Here, Are-You-Ready echo, ping-request reply
        (timestamp echoed); None for anything else. The CI-V port and the
        audio port call this with the same packet and each sends the reply
        through its own funnel, so the per-port gates (reboot down-window,
        fence, keepalive/audio silence) stay at the call sites and the
        CI-V paths are unchanged.
        """
        n = len(data)
        if n == _HEADER_SIZE and ptype == _PT_ARE_YOU_THERE:
            return self._ctrl_pkt(_PT_I_AM_HERE, 0, sender_id)
        if n == _HEADER_SIZE and ptype == _PT_ARE_YOU_READY:
            return self._ctrl_pkt(_PT_ARE_YOU_READY, 0, sender_id)
        if n == _PING_SIZE and ptype == _PT_PING and data[0x10] == 0x00:
            return self._ping_reply(data, sender_id)
        return None

    def _ctrl_pkt(self, ptype: int, seq: int, client_id: int) -> bytes:
        """Build a 0x10-byte control/discovery packet."""
        pkt = bytearray(_HEADER_SIZE)
        struct.pack_into("<I", pkt, 0x00, _HEADER_SIZE)
        struct.pack_into("<H", pkt, 0x04, ptype)
        struct.pack_into("<H", pkt, 0x06, seq)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        return bytes(pkt)

    def _ping_reply(self, data: bytes, client_id: int) -> bytes:
        """Build a ping reply echoing the received timestamp."""
        pkt = bytearray(_PING_SIZE)
        struct.pack_into("<I", pkt, 0x00, _PING_SIZE)
        struct.pack_into("<H", pkt, 0x04, _PT_PING)
        seq = struct.unpack_from("<H", data, 6)[0]
        struct.pack_into("<H", pkt, 0x06, seq)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        pkt[0x10] = 0x01  # reply flag
        pkt[0x11:0x15] = data[0x11:0x15]  # echo timestamp
        return bytes(pkt)

    def _ping_request(self, client_id: int, seq: int) -> bytes:
        """Build a radio-originated ping REQUEST (wfview-mode discovery).

        Same 0x15-byte shape as :meth:`_ping_reply` with the request flag
        (0x00) and the radio's own monotonic-ms time field, mirroring how
        the production client builds its pings (``core/transport.py``:
        ``_build_ping``) — the unit matches that builder; the G7250
        recording it was checked against only shows one 4-byte value
        (MOR-4436, UNRECORDED unit). The caller numbers it in its port's
        own ping sequence (``_civ_ping_seq`` / ``_audio_ping_seq``).
        """
        pkt = bytearray(_PING_SIZE)
        struct.pack_into("<I", pkt, 0x00, _PING_SIZE)
        struct.pack_into("<H", pkt, 0x04, _PT_PING)
        struct.pack_into("<H", pkt, 0x06, seq)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        pkt[0x10] = 0x00  # request flag
        ms = int(self.clock() * 1000) & 0xFFFFFFFF
        struct.pack_into("<I", pkt, 0x11, ms)
        return bytes(pkt)

    def _login_response(self, data: bytes, sender_id: int) -> bytes:
        """Build a 0x60-byte login response.

        On auth_fail, sets the error field to 0xFEFFFFFF so that
        ``parse_auth_response`` marks the response as a failure.
        """
        tok_request = struct.unpack_from("<H", data, 0x1A)[0]
        pkt = bytearray(0x60)
        struct.pack_into("<I", pkt, 0x00, 0x60)
        struct.pack_into("<H", pkt, 0x04, _PT_DATA)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, sender_id)
        struct.pack_into("<H", pkt, 0x1A, tok_request)
        if self.auth_fail:
            struct.pack_into("<I", pkt, 0x30, 0xFEFFFFFF)
        else:
            struct.pack_into("<I", pkt, 0x1C, self.token)
            # error at 0x30 stays 0x00000000 → success
            pkt[0x40:0x44] = b"FTTH"
        return bytes(pkt)

    def _token_renew_reply(self, data: bytes, sender_id: int, response: int) -> bytes:
        """Build the recorded 0x40 renew answer to a client renew packet.

        Recorded IC-7610 layout (MOR-3349 evidence): type 0, [0x14]=0x02,
        [0x15]=0x05, the request's token echoed at 0x1C, its inner
        sequence echoed at 0x16..0x17, [0x24..0x25]=07 98, sender/receiver
        ids swapped, every other byte in 0x10..0x3f zero except [0x13]=0x30,
        and the response at 0x30..0x33 (``_ERR_OK`` for the held token,
        ``_ERR_TOKEN_REJECT`` otherwise). The header sequence echoes the
        request's; that echo is a simulator choice, not a recorded fact.
        """
        pkt = bytearray(0x40)
        struct.pack_into("<I", pkt, 0x00, 0x40)
        struct.pack_into("<H", pkt, 0x04, _PT_DATA)
        struct.pack_into("<H", pkt, 0x06, struct.unpack_from("<H", data, 0x06)[0])
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, sender_id)
        pkt[0x13] = 0x30
        pkt[0x14] = 0x02
        pkt[0x15] = _TOKEN_RENEW
        pkt[0x16:0x18] = data[0x16:0x18]
        struct.pack_into("<I", pkt, 0x1C, struct.unpack_from("<I", data, 0x1C)[0])
        pkt[0x24:0x26] = b"\x07\x98"
        struct.pack_into("<I", pkt, 0x30, response & 0xFFFFFFFF)
        return bytes(pkt)

    def _guid_conninfo(self, sender_id: int) -> bytes:
        """Build a 0x90-byte conninfo that the radio sends after token-ack.

        The client reads the 16-byte GUID from offset 0x20.
        """
        pkt = bytearray(0x90)
        struct.pack_into("<I", pkt, 0x00, 0x90)
        struct.pack_into("<H", pkt, 0x04, _PT_DATA)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, sender_id)
        # Fake GUID at 0x20-0x30
        pkt[0x20:0x30] = bytes(range(0x01, 0x11))
        return bytes(pkt)

    def _conninfo_notice(self, client_id: int) -> bytes:
        """Build the unsolicited 0x90 conninfo notice (busy=0, "session free").

        Recorded IC-7610 layout (bench capture MOR-2625/2627 and recording
        w2): request-type 0x00 (radio-originated) at 0x15; every field from
        0x20 on is zero — GUID area 0x20..0x30, device name 0x40..0x60, the
        busy u32 at 0x60 (0 = "free"), client name 0x64..0x74 and client IP
        0x84. The production parser
        ``ControlPhaseRuntime._on_conninfo_notice`` reads the u32 at 0x60 and
        classifies busy=0 as the radio having freed the LAN session.
        """
        pkt = bytearray(0x90)
        struct.pack_into("<I", pkt, 0x00, 0x90)
        struct.pack_into("<H", pkt, 0x04, _PT_DATA)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, client_id)
        pkt[0x15] = _CONNINFO_NOTICE_REQUEST_TYPE
        return bytes(pkt)

    def _send_conninfo_notice(self, addr: tuple[str, int], client_id: int) -> None:
        """Send the 0x90 notice through the same outbound funnel as replies."""
        if self._ctrl_proto is not None:
            self._send(self._ctrl_proto, self._conninfo_notice(client_id), addr, "ctrl")

    def _status_response(
        self,
        sender_id: int,
        *,
        civ_port: int | None = None,
        error: int = _ERR_OK,
    ) -> bytes:
        """Build a 0x50-byte status packet carrying the CI-V port number.

        Layout mirrors ``parse_status_response`` in auth.py (line ~400)
        and ``_build_status`` in test_radio_connect.py:
          offset 0x30 (LE u32) = error code
          offset 0x42 (BE u16) = CIV port
          offset 0x46 (BE u16) = audio port

        Args:
            sender_id: client connection ID to address the reply to.
            civ_port: CI-V port to advertise; ``None`` = the real bound port,
                ``0`` = not-ready / busy reject.
            error: error code written little-endian at 0x30
                (``0xFFFFFFFF`` = previous-session-active).
        """
        pkt = bytearray(0x50)
        struct.pack_into("<I", pkt, 0x00, 0x50)
        struct.pack_into("<H", pkt, 0x04, _PT_DATA)
        struct.pack_into("<I", pkt, 0x08, self.radio_id)
        struct.pack_into("<I", pkt, 0x0C, sender_id)
        struct.pack_into("<I", pkt, 0x30, error & 0xFFFFFFFF)
        port = self._actual_civ_port if civ_port is None else civ_port
        struct.pack_into(">H", pkt, 0x42, port)
        # The audio port is the bound listener when one is up; otherwise
        # a dummy adjacent port, excluding this simulator's live endpoints.
        if port == 0:
            audio_port = 0
        elif self._actual_audio_port:
            audio_port = self._actual_audio_port
        else:
            audio_port = port + 1 if port < 65535 else 65534
            while audio_port in (port, self._actual_ctrl_port, self._actual_civ_port):
                audio_port = audio_port + 1 if audio_port < 65535 else 1
        struct.pack_into(">H", pkt, 0x46, audio_port)
        return bytes(pkt)
