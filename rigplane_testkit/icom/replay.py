"""Replay side of the session recorder: answer CI-V from a recording.

Pure, socket-free.  :class:`Recording` loads the JSONL written by
:class:`~rigplane_testkit.icom.recorder.IcomSessionRecorder`;
:class:`ReplayResponder` keys recorded CI-V request → reply pairs and answers
lookups, and reports the frames the radio sent without a matching request as
the unsolicited timeline.  :class:`RecordedAnswerTable` answers CI-V
requests from the civ_pairs rows of one transport.
"""

from __future__ import annotations

import json
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal

from rigplane_testkit.fixture_rows import CivPairRow, civ_rows

_CIV_HEADER_SIZE = 0x15  # bytes before the CI-V frame in a DATA packet
_CIV_PREAMBLE = b"\xfe\xfe"
_CIV_TERM = 0xFD
_CIV_ACK = 0xFB
_CIV_NAK = 0xFA


@dataclass(frozen=True, slots=True)
class Record:
    """One recorded datagram (a parsed JSONL line)."""

    t: float  # seconds since recording start
    direction: str  # "c2r" | "r2c"
    port: str  # "control" | "civ" | "audio"
    data: bytes
    redacted: tuple[str, ...] = ()


def extract_civ_frame(packet: bytes) -> bytes | None:
    """Pull the CI-V frame out of a DATA packet; None if not a CI-V carrier."""
    if len(packet) <= _CIV_HEADER_SIZE:
        return None
    datalen = struct.unpack_from("<H", packet, 0x11)[0]
    frame = packet[_CIV_HEADER_SIZE : _CIV_HEADER_SIZE + datalen]
    if len(frame) < 6 or frame[:2] != _CIV_PREAMBLE or frame[-1] != _CIV_TERM:
        return None
    return frame


def request_key(frame: bytes) -> tuple[int, int | None, bytes]:
    """Lookup key for a CI-V request: (cmd, subcmd, 2-byte data prefix).

    Commands without a subcommand (e.g. ``05`` set-frequency) fold their
    first payload bytes into the data-prefix slot, so two requests of the
    same command whose payloads share the first two bytes collapse onto one
    key.  Acceptable for replies: such commands are answered by a bare
    ACK/NAK whose bytes are identical for every request of that command, so
    the latest recording wins and a collided entry still answers correctly.
    """
    cmd = frame[4]
    payload = frame[5:-1]
    sub = payload[0] if payload else None
    rest = payload[1:3] if len(payload) > 1 else b""
    return (cmd, sub, rest)


class Recording:
    """A loaded recorder JSONL file."""

    def __init__(self, records: list[Record]) -> None:
        self.records = records

    @classmethod
    def load(cls, path: str | Path) -> Recording:
        """Parse a recorder JSONL file into records (order preserved)."""
        records: list[Record] = []
        with Path(path).open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                records.append(
                    Record(
                        t=float(obj["t"]),
                        direction=obj["dir"],
                        port=obj["port"],
                        data=bytes.fromhex(obj["hex"]),
                        redacted=tuple(obj.get("redacted", ())),
                    )
                )
        return cls(records)

    def civ_frames(
        self, direction: str | None = None
    ) -> Iterator[tuple[float, str, bytes]]:
        """Yield ``(t, direction, frame)`` for every CI-V-carrying record."""
        for rec in self.records:
            if rec.port != "civ":
                continue
            if direction is not None and rec.direction != direction:
                continue
            frame = extract_civ_frame(rec.data)
            if frame is not None:
                yield (rec.t, rec.direction, frame)


@dataclass
class ReplayResponder:
    """Answers CI-V requests with the bytes the radio actually answered.

    Built from a :class:`Recording`: walk the CI-V port in time order, match
    each radio frame to a pending request it plausibly answers, and keep the
    reply under the request's :func:`request_key` — latest recording wins.
    Radio frames that match no pending request are the unsolicited stream.

    Matching: a data reply pairs with the earliest pending request that
    shares its command, and its subcommand when the request has one; a bare
    ACK/NAK (0xFB/0xFA stands in the command slot and names no command)
    pairs with the most recent pending request — the client awaits each
    reply before sending the next, which keeps a request whose reply was
    lost from stealing later answers.

    Heuristic limits: an unsolicited frame sharing a command (and
    subcommand, when present) with an in-flight request is attributed as
    that request's reply; only a radio frame byte-identical to a pending
    request escapes that attribution — it is the LAN CI-V echo, skipped by
    ``__post_init__`` as neither reply nor unsolicited. A bare ACK/NAK
    is given to the request echoed last: a guess that holds while no packet
    was lost, since a recording that lost one request's answer and the next
    one's echo reads the same as a normal one. On a transport without an
    echo and with several requests outstanding the owner is not recoverable,
    and it is given to the most recent one.
    """

    recording: Recording
    answers: dict[tuple[int, int | None, bytes], bytes] = field(default_factory=dict)
    unanswered: list[bytes] = field(default_factory=list)
    _unsolicited: list[tuple[float, bytes]] = field(default_factory=list)

    def __post_init__(self) -> None:
        pending: list[bytes] = []  # client frames awaiting a reply, in order
        echoed: bytes | None = None  # the request the radio echoed last
        for _t, direction, frame in self.recording.civ_frames():
            if direction == "c2r":
                pending.append(frame)
                continue
            if frame in pending:
                # LAN CI-V echo: the radio sends every request back
                # byte-identical before its reply — neither reply nor
                # unsolicited, and the request stays pending.
                echoed = frame
                continue
            match = self._match(pending, frame, echoed)
            if match is not None:
                pending.remove(match)
                if match == echoed:
                    echoed = None  # an echo counts for one send only
                self.answers[request_key(match)] = frame
            else:
                self._unsolicited.append((_t, frame))

    @staticmethod
    def _match(
        pending: list[bytes], reply: bytes, echoed: bytes | None
    ) -> bytes | None:
        if not pending:
            return None
        if reply[4] in (_CIV_ACK, _CIV_NAK):
            # ACK/NAK names no command. The radio answers right after its
            # echo, so the last echoed request owns it, even when the client
            # has already sent the next one; with no echo, the most recent.
            return echoed if echoed in pending else pending[-1]
        reply_sub = request_key(reply)[1]
        for req in pending:
            cmd, sub, _ = request_key(req)
            if cmd == reply[4] and (sub is None or sub == reply_sub):
                return req
        return None

    def respond(self, request_frame: bytes) -> bytes | None:
        """Return the recorded reply for a request frame, else None.

        Misses are appended to :attr:`unanswered`.
        """
        reply = self.answers.get(request_key(request_frame))
        if reply is None:
            self.unanswered.append(request_frame)
        return reply

    def unsolicited(self) -> Iterator[tuple[float, bytes]]:
        """Yield ``(t, frame)`` for radio frames with no matching request."""
        yield from self._unsolicited


def _frame_body(frame: bytes) -> bytes:
    """The CI-V body: from the command byte to before the FD terminator."""
    return frame[4:-1]


def _longest_prefix(
    keys: Iterator[bytes] | set[bytes] | dict[bytes, bytes], body: bytes
) -> bytes | None:
    """The longest key that is a proper prefix of ``body``, else None."""
    matches = [key for key in keys if len(body) > len(key) and body.startswith(key)]
    return max(matches, key=len) if matches else None


@dataclass(frozen=True, slots=True)
class RecordedCivAnswer:
    """What the table knows about one request body.

    ``reply`` is the reply frame for ``kind == "reply"`` and ``None`` for
    ``"silence"`` (the recording shows the radio did not answer).
    """

    kind: Literal["reply", "silence"]
    reply: bytes | None


class RecordedAnswerTable:
    """The recorded request → reply facts of one transport, as an answer table.

    Pure and socket-free, like :class:`ReplayResponder`, but keyed on the
    CI-V body (the bytes from the command byte to before ``FD`` — addresses
    excluded) so one table serves any controller/radio address pair, and
    stateful: a recorded write updates the register its read selector keys.

    Built by :meth:`from_civ_pairs` from the rows of one transport:

    - a recorded **data** reply whose body starts with the request body
      registers: the request body (the read selector) keys the rest of the
      reply body.  A data reply that does not start with its request body is
      a fixed answer for that exact request body.
    - a recorded **ACK** whose request body extends a register key recorded
      earlier makes that key (the longest such one) writable; any other
      recorded ACK is a plain ACK for that exact body.
    - a recorded **NAK** NAKs that exact request body.
    - a recorded request with **no reply row** (the radio did not answer) is
      recorded silence for that exact request body; a reply recorded for the
      same body always beats it.
    - ``echo`` is true when the transport's rows show the radio echoing
      requests (an ``r2c`` row equal to the ``c2r`` row before it), read
      from the rows — never from the transport name.

    :meth:`lookup` returns a :class:`RecordedCivAnswer` — the reply frame
    addressed back to the requester (to/from swapped), or recorded silence —
    and None for a body the recording never saw.  It tries the exact request
    body first, in this order: recorded NAK, fixed answer, register read,
    plain ACK, recorded silence.  A body with no exact entry that extends a
    writable register key is a write: the remainder after the longest such
    key is stored into that register and the answer is an ACK.  Any other
    body is unrecorded.  :meth:`answer` is the reply frame alone: None for
    silence and for an unrecorded body alike.
    """

    def __init__(self) -> None:
        self.echo = False
        self._registers: dict[bytes, bytes] = {}  # read selector -> value
        self._fixed: dict[bytes, bytes] = {}  # exact body -> reply body
        self._writes: set[bytes] = set()  # register keys a recorded ACK wrote
        self._acks: set[bytes] = set()  # exact bodies with a plain recorded ACK
        self._naks: set[bytes] = set()  # exact bodies with a recorded NAK
        self._silent: set[bytes] = set()  # exact bodies the radio never answered

    @classmethod
    def from_civ_pairs(
        cls, rows: Iterable[CivPairRow | Mapping[str, Any]], transport: str
    ) -> RecordedAnswerTable:
        """Build the table from the civ_pairs rows of one ``transport``.

        ``rows`` are :class:`~rigplane_testkit.fixture_rows.CivPairRow`
        objects; a JSON object is parsed through the same contract.

        Pairing walks the selected rows in order: each ``c2r`` row, its echo
        row when the transport echoes, and the next ``r2c`` row — the reply
        that closes the request, or None when no radio answer preceded the
        next client request.
        """
        frames = [
            (row.dir, row.frame) for row in civ_rows(rows) if row.transport == transport
        ]
        table = cls()
        table.echo = any(
            direction == "r2c" and index > 0 and frames[index - 1] == ("c2r", frame)
            for index, (direction, frame) in enumerate(frames)
        )
        index = 0
        while index < len(frames):
            direction, request = frames[index]
            index += 1
            if direction != "c2r":
                continue
            if table.echo and index < len(frames) and frames[index] == ("r2c", request):
                index += 1  # the radio's echo of the request, not its reply
            reply = None
            if index < len(frames) and frames[index][0] == "r2c":
                reply = frames[index][1]
                index += 1
            table._learn(request, reply)
        return table

    def _learn(self, request: bytes, reply: bytes | None) -> None:
        body = _frame_body(request)
        if reply is None:
            self._silent.add(body)
            return
        self._silent.discard(body)
        reply_body = _frame_body(reply)
        if reply_body == bytes([_CIV_ACK]):
            key = _longest_prefix(self._registers, body)
            if key is None:
                self._acks.add(body)
            else:
                self._writes.add(key)
        elif reply_body == bytes([_CIV_NAK]):
            self._naks.add(body)
        elif reply_body.startswith(body):
            self._registers[body] = reply_body[len(body) :]
        else:
            self._fixed[body] = reply_body

    def lookup(self, frame: bytes) -> RecordedCivAnswer | None:
        """The recorded answer to one request frame (order: class docstring).

        None means the recording never saw this request body.
        """
        body = _frame_body(frame)
        if body in self._naks:
            return self._recorded(frame, bytes([_CIV_NAK]))
        if body in self._fixed:
            return self._recorded(frame, self._fixed[body])
        if body in self._registers:
            return self._recorded(frame, body + self._registers[body])
        if body in self._acks:
            return self._recorded(frame, bytes([_CIV_ACK]))
        if body in self._silent:
            return RecordedCivAnswer("silence", None)
        key = _longest_prefix(self._writes, body)
        if key is not None:
            self._registers[key] = body[len(key) :]
            return self._recorded(frame, bytes([_CIV_ACK]))
        return None

    def answer(self, frame: bytes) -> bytes | None:
        """The reply frame to one request frame; None for silence or a miss."""
        recorded = self.lookup(frame)
        return None if recorded is None else recorded.reply

    @classmethod
    def _recorded(cls, request: bytes, body: bytes) -> RecordedCivAnswer:
        return RecordedCivAnswer("reply", cls._reply(request, body))

    @staticmethod
    def _reply(request: bytes, body: bytes) -> bytes:
        """The reply frame: addresses swapped, ``body`` as the CI-V body."""
        return (
            _CIV_PREAMBLE + bytes([request[3], request[2]]) + body + bytes([_CIV_TERM])
        )
