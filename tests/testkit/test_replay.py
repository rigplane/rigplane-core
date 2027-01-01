"""Replayer tests: synthetic JSONL unit coverage + a real recorded session.

Covers the MOR-3216 replayer contract: ``Recording.load``,
``ReplayResponder.respond`` (latest wins, misses land in ``unanswered``) and
``unsolicited()`` ordering — including against a session recorded through the
proxy with the production client.
"""

from __future__ import annotations

import asyncio
import json
import struct
from pathlib import Path

import pytest
from rigplane.radio import IcomRadio

from rigplane_testkit.icom import (
    IcomSessionRecorder,
    MockIcomRadio,
    Recording,
    ReplayResponder,
)
from rigplane_testkit.icom.replay import (
    RecordedAnswerTable,
    RecordedCivAnswer,
    extract_civ_frame,
    request_key,
)

from _perf_helpers import fast_connect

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


def _write_jsonl(path, entries: list[tuple[float, str, bytes]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for t, direction, data in entries:
            fh.write(
                json.dumps({"t": t, "dir": direction, "port": "civ", "hex": data.hex()})
                + "\n"
            )


def _synthetic_recording(tmp_path) -> Recording:
    freq_req = _civ(0x03, to=_RADIO_ADDR, frm=_CONTROLLER)
    mode_req = _civ(0x04, to=_RADIO_ADDR, frm=_CONTROLLER)
    reply1 = _civ(0x03, _freq_bcd(14_074_000), to=_CONTROLLER, frm=_RADIO_ADDR)
    reply2 = _civ(0x03, _freq_bcd(7_074_000), to=_CONTROLLER, frm=_RADIO_ADDR)
    mode_reply = _civ(0x04, b"\x01\x01", to=_CONTROLLER, frm=_RADIO_ADDR)
    unso1 = _civ(0x03, _freq_bcd(14_074_010), to=0x00, frm=_RADIO_ADDR)
    unso2 = _civ(0x03, _freq_bcd(14_074_020), to=0x00, frm=_RADIO_ADDR)
    _write_jsonl(
        tmp_path / "syn.jsonl",
        [
            (0.10, "c2r", _civ_packet(freq_req)),
            (0.11, "r2c", _civ_packet(reply1)),
            (0.20, "r2c", _civ_packet(unso1)),
            (0.30, "c2r", _civ_packet(mode_req)),
            (0.31, "r2c", _civ_packet(mode_reply)),
            (0.40, "c2r", _civ_packet(freq_req)),
            (0.41, "r2c", _civ_packet(reply2)),
            (0.50, "r2c", _civ_packet(unso2)),
        ],
    )
    return Recording.load(tmp_path / "syn.jsonl")


class TestRecordingLoad:
    def test_load_parses_rows(self, tmp_path) -> None:
        recording = _synthetic_recording(tmp_path)
        assert len(recording.records) == 8
        first = recording.records[0]
        assert first.t == 0.10
        assert first.direction == "c2r"
        assert first.port == "civ"
        assert extract_civ_frame(first.data) == _civ(
            0x03, to=_RADIO_ADDR, frm=_CONTROLLER
        )


class TestReplayResponder:
    def test_answers_recorded_request_latest_wins(self, tmp_path) -> None:
        responder = ReplayResponder(_synthetic_recording(tmp_path))
        req = _civ(0x03, to=_RADIO_ADDR, frm=_CONTROLLER)
        assert responder.respond(req) == _civ(
            0x03, _freq_bcd(7_074_000), to=_CONTROLLER, frm=_RADIO_ADDR
        )
        assert responder.unanswered == []

    def test_mode_lookup_by_cmd(self, tmp_path) -> None:
        responder = ReplayResponder(_synthetic_recording(tmp_path))
        reply = responder.respond(_civ(0x04, to=_RADIO_ADDR, frm=_CONTROLLER))
        assert reply == _civ(0x04, b"\x01\x01", to=_CONTROLLER, frm=_RADIO_ADDR)

    def test_unrecorded_command_is_unanswered(self, tmp_path) -> None:
        responder = ReplayResponder(_synthetic_recording(tmp_path))
        unknown = _civ(0x1A, b"\x05", to=_RADIO_ADDR, frm=_CONTROLLER)
        assert responder.respond(unknown) is None
        assert responder.unanswered == [unknown]

    def test_subcmd_reply_not_stolen_by_lost_reply(self, tmp_path) -> None:
        """PR #4035 round 1: the ``14 01`` reply was lost on the wire, so the
        recording holds ``14 01``, then ``14 0A`` and its ``14 0A 01 28``
        answer; the answer must pair with ``14 0A`` by (cmd, subcmd), not
        with the stale ``14 01`` by cmd alone."""
        req_lost = _civ(0x14, b"\x01", to=_RADIO_ADDR, frm=_CONTROLLER)
        req_next = _civ(0x14, b"\x0a", to=_RADIO_ADDR, frm=_CONTROLLER)
        reply = _civ(0x14, b"\x0a\x01\x28", to=_CONTROLLER, frm=_RADIO_ADDR)
        path = tmp_path / "lost.jsonl"
        _write_jsonl(
            path,
            [
                (0.10, "c2r", _civ_packet(req_lost)),
                (0.20, "c2r", _civ_packet(req_next)),
                (0.21, "r2c", _civ_packet(reply)),
            ],
        )
        responder = ReplayResponder(Recording.load(path))
        assert responder.respond(req_next) == reply
        assert responder.unanswered == []
        assert list(responder.unsolicited()) == []

    def test_ack_paired_with_most_recent_request(self, tmp_path) -> None:
        """With the ``14 01`` reply lost, a later bare ACK (0xFB stands in
        the command slot and names no command) must pair with the request
        just sent, not with the stale head of the queue."""
        req_lost = _civ(0x14, b"\x01", to=_RADIO_ADDR, frm=_CONTROLLER)
        req_set = _civ(0x05, _freq_bcd(14_074_000), to=_RADIO_ADDR, frm=_CONTROLLER)
        ack = _civ(0xFB, to=_CONTROLLER, frm=_RADIO_ADDR)
        path = tmp_path / "ack.jsonl"
        _write_jsonl(
            path,
            [
                (0.10, "c2r", _civ_packet(req_lost)),
                (0.20, "c2r", _civ_packet(req_set)),
                (0.21, "r2c", _civ_packet(ack)),
            ],
        )
        responder = ReplayResponder(Recording.load(path))
        assert responder.respond(req_set) == ack
        assert responder.unanswered == []

    def test_unsolicited_in_order(self, tmp_path) -> None:
        responder = ReplayResponder(_synthetic_recording(tmp_path))
        timeline = list(responder.unsolicited())
        assert [t for t, _ in timeline] == [0.20, 0.50]
        assert all(f[4] == 0x03 for _, f in timeline)

    def test_request_key_shape(self) -> None:
        assert request_key(_civ(0x03, to=_RADIO_ADDR, frm=_CONTROLLER)) == (
            0x03,
            None,
            b"",
        )
        assert request_key(_civ(0x14, b"\x0a", to=_RADIO_ADDR, frm=_CONTROLLER)) == (
            0x14,
            0x0A,
            b"",
        )


class TestReplayFromRecordedSession:
    async def test_get_freq_answered_with_recorded_bytes(self, tmp_path) -> None:
        mock = MockIcomRadio(username="replayuser", password="replaypass1")
        await mock.start()
        out = tmp_path / "session.jsonl"
        # The upstream sockets bind the wildcard, and under xdist another
        # worker's simulator can still be sending CI-V to a client port the
        # OS handed this recorder again (the leak ``_UdpClient`` in
        # test_simulator_faults.py filters on the client side). Unfiltered,
        # such a frame lands in the recording as a radio frame no request of
        # ours drew (MOR-6908); the strict source check drops it unrecorded.
        recorder = IcomSessionRecorder(
            "127.0.0.1", mock.control_port, out, strict_upstream_source=True
        )
        await recorder.start()
        try:
            radio = IcomRadio(
                host="127.0.0.1",
                port=recorder.control_port,
                username="replayuser",
                password="replaypass1",
                model="IC-7610",
            )
            with fast_connect():
                await radio.connect()

            def _wire_note() -> str:
                """The proxy's own counters: where a datagram stopped (MOR-6908)."""
                channels = "; ".join(
                    f"{name}: dropped={ch.dropped} foreign={ch.foreign_dropped} "
                    f"send_errors={ch.send_errors}"
                    for name, ch in recorder._channels.items()  # noqa: SLF001
                )
                return f"records={recorder.records_written}; {channels}"

            assert await radio.get_freq() == 14_074_000, _wire_note()
            mock.set_frequency(7_074_000)
            # A reply that is lost or later than the CAT wait is answered from
            # the cache (documented ``get_freq`` behaviour), so ask until the
            # radio's own answer arrives, up to the stuck-run bound (MOR-6908).
            try:
                async with asyncio.timeout(25.0):
                    while await radio.get_freq() != 7_074_000:
                        pass
            except TimeoutError:
                pytest.fail(f"no fresh frequency reply; {_wire_note()}")
            # The checks below are about the exchange above. disconnect() then
            # releases PTT, and the radio's answer to that write can arrive
            # after the readback was sent, which pairs it with the wrong
            # request (MOR-6908).
            recorded_before_disconnect = recorder.records_written
            await radio.disconnect()
        finally:
            await recorder.stop()
            await mock.stop()

        recording = Recording(Recording.load(out).records[:recorded_before_disconnect])
        trace = _civ_trace(recording)
        responder = ReplayResponder(recording)
        # An IC-7610's MAIN is read by its own address, 25 00.
        req = _civ(0x25, b"\x00", to=_RADIO_ADDR, frm=_CONTROLLER)
        # Latest wins: the second get_freq reply (7 074 000 Hz BCD).
        expected = _civ(
            0x25, b"\x00" + _freq_bcd(7_074_000), to=_CONTROLLER, frm=_RADIO_ADDR
        )
        assert responder.respond(req) == expected, trace
        assert responder.unanswered == [], trace
        # No unsolicited traffic was enabled, so only the open marker (cmd 0x00)
        # may appear on the timeline.
        unsolicited = [(round(t, 3), f.hex()) for t, f in responder.unsolicited()]
        assert all(f[4] == 0x00 for _, f in responder.unsolicited()), (
            f"unsolicited {unsolicited}; recorded CI-V:\n{trace}"
        )


def _civ_trace(recording: Recording) -> str:
    """The recorded CI-V exchange, one frame per line (a failure diagnostic)."""
    return "\n".join(
        f"{t:9.3f} {direction} {frame.hex()}"
        for t, direction, frame in recording.civ_frames()
    )


# ---------------------------------------------------------------------------
# RecordedAnswerTable: the recorded request -> reply facts of one transport
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "ic7610"

# Frames of the hand-built row sets below: controller 0xE0 <-> radio 0x98.
_READ = "fefe98e0140afd"  # body 14 0a: a level read
_READ_REPLY = "fefee098140a0013fd"  # body 14 0a 00 13: starts with the request body
_WRITE = "fefe98e0140a0020fd"  # body 14 0a 00 20: register key + value
_WRITE_THEN_READ_REPLY = "fefee098140a0020fd"
_ACK = "fefee098fbfd"
_NAK = "fefee098fafd"
_NAKED_REQUEST = "fefe98e01a01fd"
_UNKNOWN_REQUEST = "fefe98e00700fd"
_FIXED_REQUEST = "fefe98e02600fd"
_FIXED_REPLY = "fefee098270000a5fd"  # body 27 00 00 a5: does not start with 26 00


def _pair_rows(
    pairs: list[tuple[str, str | None]], *, transport: str = "usb", echo: bool = False
) -> list[dict]:
    """civ_pairs-shaped rows: each request, its echo row when ``echo``, its reply."""
    rows: list[dict] = []
    t = 0.0
    for request, reply in pairs:
        t += 0.1
        rows.append(
            {
                "window": "w",
                "transport": transport,
                "t": t,
                "dir": "c2r",
                "frame": request,
            }
        )
        if echo:
            t += 0.001
            rows.append(
                {
                    "window": "w",
                    "transport": transport,
                    "t": t,
                    "dir": "r2c",
                    "frame": request,
                }
            )
        if reply is not None:
            t += 0.001
            rows.append(
                {
                    "window": "w",
                    "transport": transport,
                    "t": t,
                    "dir": "r2c",
                    "frame": reply,
                }
            )
    return rows


class TestRecordedAnswerTable:
    def test_recorded_read_answered_with_recorded_value(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)]), "usb"
        )
        assert table.answer(bytes.fromhex(_READ)) == bytes.fromhex(_READ_REPLY)

    def test_recorded_write_stores_value_and_next_read_returns_it(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY), (_WRITE, _ACK)]), "usb"
        )
        assert table.answer(bytes.fromhex(_WRITE)) == bytes.fromhex(_ACK)
        assert table.answer(bytes.fromhex(_READ)) == bytes.fromhex(
            _WRITE_THEN_READ_REPLY
        )

    def test_a_write_is_stored_in_the_longest_register_key_that_prefixes_it(
        self,
    ) -> None:
        """Two nested register keys: body 14 0a (the outer) and 14 0a 01 (the
        inner).  A write extending the inner key must land in the inner
        register; choosing the shortest prefix stores it in the outer one."""
        inner_read = "fefe98e0140a01fd"
        inner_read_reply = "fefee098140a010020fd"
        outer_write = "fefe98e0140a0055fd"  # extends 14 0a only
        inner_write = "fefe98e0140a010077fd"  # extends 14 0a and 14 0a 01
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows(
                [
                    (_READ, _READ_REPLY),
                    (inner_read, inner_read_reply),
                    (outer_write, _ACK),
                    (inner_write, _ACK),
                ]
            ),
            "usb",
        )
        new_inner_write = "fefe98e0140a010088fd"  # same inner key, a new value
        assert table.answer(bytes.fromhex(new_inner_write)) == bytes.fromhex(_ACK)
        assert table.answer(bytes.fromhex(inner_read)) == bytes.fromhex(
            "fefee098140a010088fd"
        )
        assert table.answer(bytes.fromhex(_READ)) == bytes.fromhex(_READ_REPLY)

    def test_unknown_request_returns_none(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)]), "usb"
        )
        assert table.answer(bytes.fromhex(_UNKNOWN_REQUEST)) is None

    def test_recorded_nak_is_naked(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_NAKED_REQUEST, _NAK)]), "usb"
        )
        assert table.answer(bytes.fromhex(_NAKED_REQUEST)) == bytes.fromhex(_NAK)

    def test_data_reply_not_starting_with_the_request_body_is_a_fixed_answer(
        self,
    ) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_FIXED_REQUEST, _FIXED_REPLY)]), "usb"
        )
        assert table.answer(bytes.fromhex(_FIXED_REQUEST)) == bytes.fromhex(
            _FIXED_REPLY
        )

    def test_ack_without_a_register_prefix_is_a_plain_ack(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_UNKNOWN_REQUEST, _ACK)]), "usb"
        )
        assert table.answer(bytes.fromhex(_UNKNOWN_REQUEST)) == bytes.fromhex(_ACK)

    def test_answer_swaps_the_addresses_of_the_actual_request(self) -> None:
        """The table keys on the frame body, so a request from another
        controller address is answered back to that address."""
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)]), "usb"
        )
        assert table.answer(bytes.fromhex("fefe98e1140afd")) == bytes.fromhex(
            "fefee198140a0013fd"
        )

    def test_echo_fact_comes_from_the_rows_not_the_transport_name(self) -> None:
        """Mutation pin: deriving ``echo`` from the transport name flips both
        halves of this test — the rows alone carry the fact."""
        echoing = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)], transport="usb", echo=True), "usb"
        )
        assert echoing.echo is True
        silent = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)], transport="lan", echo=False), "lan"
        )
        assert silent.echo is False

    def test_echo_fact_from_the_ic7610_fixture_on_both_transports(self) -> None:
        rows = [
            json.loads(line)
            for line in (_FIXTURES / "civ_pairs.jsonl").read_text().splitlines()
            if line
        ]
        # tests/fixtures/ic7610/README.md: on LAN the radio echoes every
        # request; on its USB CI-V port the echo is off.
        assert RecordedAnswerTable.from_civ_pairs(rows, "lan").echo is True
        assert RecordedAnswerTable.from_civ_pairs(rows, "usb").echo is False

    def test_pairing_skips_the_echo_row_on_an_echoing_transport(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)], transport="lan", echo=True), "lan"
        )
        assert table.answer(bytes.fromhex(_READ)) == bytes.fromhex(_READ_REPLY)


class TestRecordedSilence:
    """A request with no reply row is a recorded fact (silence), not a miss."""

    def test_request_without_a_reply_row_is_recorded_silence(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY), (_UNKNOWN_REQUEST, None)]), "usb"
        )
        silent = table.lookup(bytes.fromhex(_UNKNOWN_REQUEST))
        assert silent == RecordedCivAnswer("silence", None)
        assert table.answer(bytes.fromhex(_UNKNOWN_REQUEST)) is None

    def test_an_unseen_body_is_a_miss_not_silence(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY), (_UNKNOWN_REQUEST, None)]), "usb"
        )
        assert table.lookup(bytes.fromhex(_NAKED_REQUEST)) is None

    def test_a_recorded_reply_is_a_reply_result(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, _READ_REPLY)]), "usb"
        )
        assert table.lookup(bytes.fromhex(_READ)) == RecordedCivAnswer(
            "reply", bytes.fromhex(_READ_REPLY)
        )

    def test_silence_is_per_body_not_per_address(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_UNKNOWN_REQUEST, None)]), "usb"
        )
        other_address = bytes.fromhex("fefe94e00700fd")
        assert table.lookup(other_address) == RecordedCivAnswer("silence", None)

    def test_a_reply_recorded_for_the_same_body_wins_over_silence(self) -> None:
        table = RecordedAnswerTable.from_civ_pairs(
            _pair_rows([(_READ, None), (_READ, _READ_REPLY)]), "usb"
        )
        assert table.lookup(bytes.fromhex(_READ)) == RecordedCivAnswer(
            "reply", bytes.fromhex(_READ_REPLY)
        )

    def test_silence_follows_the_selected_transport_only(self) -> None:
        rows = _pair_rows([(_UNKNOWN_REQUEST, None)], transport="lan")
        table = RecordedAnswerTable.from_civ_pairs(rows, "usb")
        assert table.lookup(bytes.fromhex(_UNKNOWN_REQUEST)) is None
