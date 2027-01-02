"""Replayer LAN CI-V echo skip.

The real IC-7610 echoes every CI-V request frame back byte-identical on the
LAN CI-V port immediately before its reply. A hand-built Recording below pins
that ReplayResponder skips the echo: it is neither the reply nor unsolicited.
"""

from __future__ import annotations

import struct

from rigplane_testkit.icom import Record, Recording, ReplayResponder

_RADIO_ADDR = 0x98
_CONTROLLER = 0xE0


def _civ(cmd: int, payload: bytes = b"", *, to: int, frm: int) -> bytes:
    return b"\xfe\xfe" + bytes([to, frm, cmd]) + payload + b"\xfd"


def _civ_packet(frame: bytes) -> bytes:
    """Wrap a CI-V frame in the 0x15-byte DATA header the recorder captures."""
    pkt = bytearray(0x15 + len(frame))
    struct.pack_into("<I", pkt, 0x00, len(pkt))
    struct.pack_into("<H", pkt, 0x11, len(frame))
    pkt[0x15:] = frame
    return bytes(pkt)


def _freq_bcd(hz: int) -> bytes:
    digits = f"{hz:010d}"
    return bytes(
        (int(digits[9 - 2 * i - 1]) << 4) | int(digits[9 - 2 * i]) for i in range(5)
    )


class TestReplayEchoSkip:
    def test_echo_skipped_reply_answers_and_nothing_unsolicited(self) -> None:
        """c2r request, r2c byte-identical echo, r2c reply: respond returns the
        reply and the echo lands nowhere (established by respond + unsolicited
        below)."""
        request = _civ(0x03, to=_RADIO_ADDR, frm=_CONTROLLER)
        reply = _civ(0x03, _freq_bcd(14_074_000), to=_CONTROLLER, frm=_RADIO_ADDR)
        recording = Recording(
            [
                Record(t=0.10, direction="c2r", port="civ", data=_civ_packet(request)),
                Record(t=0.11, direction="r2c", port="civ", data=_civ_packet(request)),
                Record(t=0.12, direction="r2c", port="civ", data=_civ_packet(reply)),
            ]
        )
        responder = ReplayResponder(recording)
        assert responder.respond(request) == reply
        assert list(responder.unsolicited()) == []

    def test_nak_goes_to_the_echoed_write_not_the_read_already_sent(self) -> None:
        """MOR-7197: the client sends a read before the radio has refused the
        write before it. The NAK follows the write's echo, so it is the
        write's; the read keeps its echo and reply."""
        write = _civ(0x1C, b"\x00\x00", to=_RADIO_ADDR, frm=_CONTROLLER)
        read = _civ(0x1C, b"\x00", to=_RADIO_ADDR, frm=_CONTROLLER)
        nak = _civ(0xFA, to=_CONTROLLER, frm=_RADIO_ADDR)
        reply = _civ(0x1C, b"\x00\x00", to=_CONTROLLER, frm=_RADIO_ADDR)
        order = [
            ("c2r", write),
            ("c2r", read),
            ("r2c", write),
            ("r2c", nak),
            ("r2c", read),
            ("r2c", reply),
        ]
        recording = Recording(
            [
                Record(t=i / 100, direction=d, port="civ", data=_civ_packet(f))
                for i, (d, f) in enumerate(order)
            ]
        )
        responder = ReplayResponder(recording)
        assert list(responder.unsolicited()) == []
        assert responder.respond(write) == nak
        assert responder.respond(read) == reply

    def test_an_answered_echo_does_not_claim_the_same_request_sent_again(
        self,
    ) -> None:
        """An echo belongs to the send it answered. The same write repeated
        with its echo missing must not take the NAK of a later request."""
        write = _civ(0x1C, b"\x00\x00", to=_RADIO_ADDR, frm=_CONTROLLER)
        other = _civ(0x07, b"\x00", to=_RADIO_ADDR, frm=_CONTROLLER)
        ack = _civ(0xFB, to=_CONTROLLER, frm=_RADIO_ADDR)
        nak = _civ(0xFA, to=_CONTROLLER, frm=_RADIO_ADDR)
        order = [
            ("c2r", write),
            ("r2c", write),
            ("r2c", ack),
            ("c2r", write),
            ("c2r", other),
            ("r2c", nak),
        ]
        recording = Recording(
            [
                Record(t=i / 100, direction=d, port="civ", data=_civ_packet(f))
                for i, (d, f) in enumerate(order)
            ]
        )
        assert ReplayResponder(recording).respond(other) == nak

    def test_r2c_frame_with_no_pending_request_stays_unsolicited(self) -> None:
        """An r2c frame arriving with no pending request is unsolicited even
        when its bytes equal a request-shaped frame (the echo skip is scoped
        to pending requests, established by the non-empty timeline below)."""
        lone = _civ(0x03, to=_RADIO_ADDR, frm=_CONTROLLER)
        recording = Recording(
            [Record(t=0.10, direction="r2c", port="civ", data=_civ_packet(lone))]
        )
        responder = ReplayResponder(recording)
        assert list(responder.unsolicited()) == [(0.10, lone)]
        assert responder.answers == {}
