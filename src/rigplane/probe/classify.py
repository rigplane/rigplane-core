"""Outcome classes for both probe protocols (MOR-4464).

One class set for Yaesu CAT and CI-V: ``data`` (the reply parses as the
answer), ``refused`` (``?;`` / CI-V NAK ``0xFA``), ``ack_only`` (a bare
CI-V ACK ``0xFB`` with no data), ``silent`` (nothing arrived), ``malformed``
(unattributable bytes), ``unsolicited`` (a push in an answer slot),
``transport_error`` (the run ends). Raw bytes are always kept; the class
is a convenience, never the only record.
"""

from __future__ import annotations

from rigplane.commands import CONTROLLER_ADDR, command_carries_sub, parse_civ_frame
from rigplane.core.civ import civ_response_matches, request_key_from_frame
from rigplane.core.types import CivFrame, Mode, bcd_decode

__all__ = [
    "cat_reply_closes",
    "civ_reply_matches_request",
    "civ_reply_for_station",
    "classify_cat",
    "classify_civ",
]

#: Command byte of a CI-V refusal and of a bare acknowledgement.
_NAK = 0xFA
_ACK = 0xFB

#: CI-V dual-receiver wrapper the probe unwraps before comparing.
_CMD29 = 0x29

#: The one recorded exception to "a data reply starts with the whole
#: request body": the radio answers the SUB S-meter read ``SM1;`` with
#: the side digit echoed as 0 (rigs/ftx1.toml: get_s_meter_sub).
_ECHO_EXCEPTIONS = {"SM1;": "SM0"}


def cat_reply_closes(request: str, reply: str) -> bool:
    """Whether *reply* (with its ``;``) can answer CAT *request*.

    A data reply starts with the whole request body (``NA1;`` ->
    ``NA1x;``) or is the ``?;`` refusal. A late reply to an earlier
    request that merely shares the two-letter verb (``NA00;`` for
    ``NA1;``) is not one.
    """
    return (
        reply == "?;"
        or reply.startswith(request[:-1])
        or reply.startswith(_ECHO_EXCEPTIONS.get(request, "\0"))
    )


def _is_text_noise_free(line: str) -> bool:
    """Whether *line* holds only bytes a CAT reply may carry."""
    return all(0x20 <= ord(char) <= 0x7E for char in line)


def classify_cat(line: str, reply: str | None) -> str:
    """Classify one Yaesu CAT answer: data / refused / silent / malformed."""
    if reply is None:
        return "silent"
    if not _is_text_noise_free(reply):
        return "malformed"
    if reply == "?;":
        return "refused"
    if cat_reply_closes(line, reply):
        return "data"
    return "malformed"


def _request_frame_for_body(body: bytes) -> CivFrame:
    """The outgoing frame one CI-V probe body (without addresses) describes."""
    inner = body
    receiver: int | None = None
    if len(body) >= 3 and body[0] == _CMD29:
        receiver = body[1]
        inner = body[2:]
    command = inner[0]
    sub: int | None = None
    data = bytes(inner[1:])
    if len(inner) > 1 and command_carries_sub(command):
        sub = inner[1]
        data = bytes(inner[2:])
    return CivFrame(
        to_addr=0xE0,
        from_addr=0xE0,
        command=command,
        sub=sub,
        data=data,
        receiver=receiver,
    )


def civ_reply_for_station(reply: bytes, radio_addr: int) -> bool:
    """Filter foreign frames before attribution, including ACK and NAK."""
    try:
        frame = parse_civ_frame(reply)
    except ValueError:
        return True  # retain malformed bytes for the runner
    return frame.from_addr == radio_addr and frame.to_addr == CONTROLLER_ADDR


def civ_reply_matches_request(body: bytes, reply: bytes) -> bool:
    """Single-flight attribution for one CI-V read body and reply chunk.

    The shared core predicate (:func:`civ_response_matches` over a key
    built with :func:`request_key_from_frame`) plus the full selector
    echo: the reply data must start with the request's own data bytes.
    A delayed reply to another menu item, or a reply for the other
    receiver, therefore never answers this read; a NAK/ACK answers any
    read it follows. Both runner attribution and classification use this,
    so there is exactly one CI-V matching implementation in the probe.
    """
    try:
        frame = parse_civ_frame(reply)
    except ValueError:
        return False
    if frame.command in (_NAK, _ACK):
        return True
    request = _request_frame_for_body(body)
    return bool(
        civ_response_matches(request_key_from_frame(request), frame)
    ) and frame.data.startswith(request.data)


def classify_civ(
    body: bytes, reply: bytes | None, *, kind: str = "get", strict_values: bool = False
) -> str:
    """Classify one CI-V answer: data / refused / ack_only / silent / malformed.

    A data reply must attribute to the request via
    :func:`civ_reply_matches_request` (shared with runner attribution);
    anything else parseable is a reply to another command.
    ``kind="unknown"`` probes accept any parseable non-refusal as data:
    the point is what the radio does.
    """
    if reply is None:
        return "silent"
    try:
        frame = parse_civ_frame(reply)
    except ValueError:
        return "malformed"
    if frame.command == _NAK:
        return "refused"
    if frame.command == _ACK:
        return "ack_only"
    if kind == "unknown" or civ_reply_matches_request(body, reply):
        if strict_values:
            # IC-7110 CI-V Reference Guide p. 21. Keep the raw reply even
            # when the command matches but the documented value is absent.
            data = frame.data
            if body == b"\x03":
                if len(data) != 5:
                    return "malformed"
                try:
                    bcd_decode(data)
                except ValueError:
                    return "malformed"
            if body == b"\x04" and (
                len(data) != 2
                or data[0] not in (*range(9), Mode.DV)
                or not 1 <= data[1] <= 3
            ):
                return "malformed"
            if body == b"\x19\x00" and not data:
                return "malformed"
        return "data"
    return "malformed"
