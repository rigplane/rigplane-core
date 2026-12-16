"""Recorder end-to-end: production IcomRadio through the proxy into MockIcomRadio.

Covers the MOR-3216 recorder contract: both directions and ports in the
JSONL, credential/token redaction, and the unsolicited timeline.  Replayer
assertions live in ``test_replay.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import struct
from pathlib import Path

import pytest

from rigplane_testkit.ports import UdpPorts

from rigplane.core.auth import (
    build_conninfo_packet,
    build_login_packet,
    encode_credentials,
    parse_status_response,
)
from rigplane.radio import IcomRadio
from rigplane.testing.timing import await_until

from rigplane_testkit.icom import (
    IcomSessionRecorder,
    MockIcomRadio,
    Record,
    ReplayResponder,
    Recording,
    redact_datagram,
)

from _perf_helpers import fast_connect

_USER = "recorderuser"
_PASS = "recorderpass9"  # 12-16 chars so the encoding span is distinctive

_GUID_SALT = b"rigplane-testkit-guid:"


async def test_udp_reservations_stay_bound_until_endpoint_handoff(udp_ports) -> None:
    ports = udp_ports.reserve(3)
    assert ports == tuple(range(ports[0], ports[0] + 3))
    loop = asyncio.get_running_loop()
    transports = []
    try:
        for port in ports:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rival:
                with pytest.raises(OSError):
                    rival.bind(("127.0.0.1", port))
            transport, _ = await loop.create_datagram_endpoint(
                asyncio.DatagramProtocol, local_addr=("127.0.0.1", port)
            )
            transports.append(transport)
            assert transport.get_extra_info("sockname") == ("127.0.0.1", port)
    finally:
        for transport in transports:
            transport.close()


async def test_udp_reservation_handoff_preserves_connected_peer(udp_ports) -> None:
    (peer_port,) = udp_ports.reserve()
    (local_port,) = udp_ports.reserve()
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol,
        local_addr=("127.0.0.1", local_port),
        remote_addr=("127.0.0.1", peer_port),
    )
    try:
        assert transport.get_extra_info("sockname") == ("127.0.0.1", local_port)
        assert transport.get_extra_info("peername") == ("127.0.0.1", peer_port)
    finally:
        transport.close()


def test_unused_udp_reservations_close_without_handoff() -> None:
    ports = UdpPorts()
    try:
        (port,) = ports.reserve()
        sock = ports.pending[("127.0.0.1", port)]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rival:
            with pytest.raises(OSError):
                rival.bind(("127.0.0.1", port))
        ports.close()
        assert sock.fileno() == -1
        assert not ports.pending
    finally:
        ports.close()


def _read_rows(out: Path) -> list[dict]:
    """Parse the recorder JSONL written so far (each row is flushed on forward)."""
    return [json.loads(line) for line in out.read_text().splitlines() if line.strip()]


def _directions_and_ports_present(rows: list[dict]) -> bool:
    """Both directions and the control + CI-V ports have been recorded."""
    return {r["dir"] for r in rows} == {"c2r", "r2c"} and {"control", "civ"} <= {
        r["port"] for r in rows
    }


def _unsolicited_timeline(rows: list[dict]) -> list[tuple[float, bytes]]:
    """The responder's unsolicited stream for the already-recorded ``rows``."""
    recording = Recording(
        [
            Record(
                t=r["t"],
                direction=r["dir"],
                port=r["port"],
                data=bytes.fromhex(r["hex"]),
                redacted=tuple(r.get("redacted", ())),
            )
            for r in rows
        ]
    )
    return list(ReplayResponder(recording).unsolicited())


async def _record_session(
    tmp_path, *, unsolicited: bool
) -> tuple[MockIcomRadio, list[dict]]:
    """Drive a login + a few CI-V gets through the proxy; return JSONL rows."""
    mock = MockIcomRadio(
        username=_USER,
        password=_PASS,
        unsolicited_civ=unsolicited,
        unsolicited_interval_s=0.05,
    )
    await mock.start()
    out = tmp_path / "session.jsonl"
    recorder = IcomSessionRecorder("127.0.0.1", mock.control_port, out)
    await recorder.start()
    try:
        radio = IcomRadio(
            host="127.0.0.1",
            port=recorder.control_port,
            username=_USER,
            password=_PASS,
            model="IC-7610",
        )
        with fast_connect():
            await radio.connect()
        assert radio.connected
        await radio.get_freq()
        await radio.get_mode()
        if unsolicited:
            # The mock emits on its own cadence; wait for the frames the
            # timeline assertion reads instead of hoping a fixed sleep covers it.
            await await_until(
                lambda: len(_unsolicited_timeline(_read_rows(out))) >= 2,
                description="two unsolicited frames land in the recording",
            )
        else:
            # Handshake and query rows are recorded synchronously on forward,
            # so they are flushed once the queries return; gate on them
            # instead of sleeping for keepalives no assertion reads.
            await await_until(
                lambda: _directions_and_ports_present(_read_rows(out)),
                description="both directions and ports appear in the recording",
            )
        await radio.disconnect()
    finally:
        await recorder.stop()
        await mock.stop()
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    return mock, rows


class TestRedactDatagram:
    """Pure-function redaction over real packet builders."""

    def test_login_packet_credentials_zeroed(self) -> None:
        pkt = build_login_packet(_USER, _PASS, sender_id=1, receiver_id=2)
        safe, labels = redact_datagram("control", "c2r", pkt)
        assert labels == ["login"]
        assert safe[0x40:0x70] == bytes(0x30)
        assert encode_credentials(_USER) not in safe
        assert encode_credentials(_PASS) not in safe
        # Untouched outside the credential span.
        assert safe[:0x40] == pkt[:0x40]

    def test_conninfo_token_and_username_zeroed(self) -> None:
        pkt = build_conninfo_packet(
            sender_id=1,
            receiver_id=2,
            username=_USER,
            token=0x12345678,
            tok_request=7,
            radio_name="IC-7610",
            mac_address=bytes(6),
        )
        safe, labels = redact_datagram("control", "c2r", pkt)
        assert set(labels) == {"token", "login", "guid", "name"}
        assert safe[0x1C:0x20] == bytes(4)
        assert safe[0x60:0x70] == bytes(0x10)

    def test_login_response_token_zeroed(self) -> None:
        pkt = bytearray(0x60)
        struct.pack_into("<I", pkt, 0x1C, 0x12345678)
        safe, labels = redact_datagram("control", "r2c", bytes(pkt))
        assert labels == ["token"]
        assert safe[0x1C:0x20] == bytes(4)

    def test_radio_conninfo_token_zeroed(self) -> None:
        """Radio→client conninfo keeps the token at 0x1C (protocol.md §
        Conninfo Packet: conninfo is sent by both radio and client;
        ``build_conninfo_packet`` in ``src/rigplane/core/auth.py`` packs it
        little-endian at 0x1C..0x20)."""
        pkt = build_conninfo_packet(
            sender_id=2,
            receiver_id=1,
            username=_USER,
            token=0x12345678,
            tok_request=7,
            radio_name="IC-7610",
            mac_address=bytes(6),
        )
        safe, labels = redact_datagram("control", "r2c", pkt)
        assert labels == ["token", "guid", "name"]
        assert struct.pack("<I", 0x12345678) not in safe
        assert safe[0x1C:0x20] == bytes(4)

    def test_redact_datagram_guid(self) -> None:
        """The 0x90 GUID/MAC area (0x20..0x30, protocol.md § Conninfo
        Packet) is replaced by sha256("rigplane-testkit-guid:" + span)[:16]
        in both directions; an all-zero span stays zero with no label."""
        pkt = build_conninfo_packet(
            sender_id=2,
            receiver_id=1,
            username=_USER,
            token=0x12345678,
            tok_request=7,
            radio_name="IC-7610",
            mac_address=bytes(6),
        )
        for direction in ("r2c", "c2r"):
            safe, labels = redact_datagram("control", direction, pkt)
            assert "guid" in labels
            original = pkt[0x20:0x30]
            expected = hashlib.sha256(_GUID_SALT + original).digest()[:16]
            assert safe[0x20:0x30] == expected
            assert safe[0x20:0x30] != original

        zero = bytearray(0x90)
        struct.pack_into("<I", zero, 0x00, 0x90)
        safe, labels = redact_datagram("control", "r2c", bytes(zero))
        assert "guid" not in labels
        assert safe[0x20:0x30] == bytes(16)

    def test_redact_datagram_device_name_zeroed(self) -> None:
        """The 0x90 device-name field (0x40..0x60, protocol.md § Conninfo
        Packet; ``build_conninfo_packet`` packs ``radio_name`` there as
        plain ASCII) is user-configurable text on a real radio and is
        zeroed in both directions."""
        pkt = build_conninfo_packet(
            sender_id=2,
            receiver_id=1,
            username=_USER,
            token=0x12345678,
            tok_request=7,
            radio_name="SHACK-IC7610",
            mac_address=bytes(6),
        )
        for direction in ("r2c", "c2r"):
            safe, labels = redact_datagram("control", direction, pkt)
            assert "name" in labels
            assert safe[0x40:0x60] == bytes(0x20)
            assert b"SHACK-IC7610" not in safe

    def test_radio_conninfo_notice_name_and_ip_zeroed(self) -> None:
        """The radio-originated conninfo notice (request type 0x00 at
        0x15, r2c) has a different layout from 0x60 on than the
        client-built packet (protocol.md § Conninfo Packet documents the
        client layout only): busy flag u32 at 0x60 — read by
        ``_control_phase.py`` ``_on_conninfo_notice`` and preserved —
        then the connected client's computer name at 0x64..0x74 and IPv4
        address at 0x84..0x88 (recorded IC-7610 structure, documented in
        ``simulator.py`` ``_conninfo_notice``); name and IP are zeroed."""
        pkt = bytearray(0x90)
        struct.pack_into("<I", pkt, 0x00, 0x90)
        pkt[0x14] = 0x02  # radio reply marker
        pkt[0x15] = 0x00  # radio-originated notice
        struct.pack_into("<I", pkt, 0x1C, 0x12345678)
        struct.pack_into("<I", pkt, 0x60, 1)  # busy flag
        name = b"SHACK-DESKTOP"
        pkt[0x64 : 0x64 + len(name)] = name
        ip = bytes((192, 0, 2, 42))  # TEST-NET-1 documentation address
        pkt[0x84:0x88] = ip
        safe, labels = redact_datagram("control", "r2c", bytes(pkt))
        assert labels == ["token", "name", "ip"]
        assert safe[0x64:0x74] == bytes(0x10)
        assert safe[0x84:0x88] == bytes(4)
        assert name not in safe
        assert ip not in safe
        # The busy flag is protocol state and must survive redaction.
        assert safe[0x60:0x64] == struct.pack("<I", 1)

    def test_client_conninfo_notice_spans_not_masked(self) -> None:
        """The client-originated 0x90 (request type 0x03 at 0x15) keeps
        its own layout: the TX buffer latency u32 at 0x84..0x88
        (protocol.md § Conninfo Packet, ``build_conninfo_packet``
        ``tx_buffer``) is preserved and no "ip" label appears."""
        pkt = bytearray(0x90)
        struct.pack_into("<I", pkt, 0x00, 0x90)
        pkt[0x14] = 0x01  # request marker
        pkt[0x15] = 0x03  # client conninfo
        struct.pack_into("<I", pkt, 0x1C, 0x12345678)
        struct.pack_into(">I", pkt, 0x84, 40)  # TX buffer latency, ms
        safe, labels = redact_datagram("control", "c2r", bytes(pkt))
        assert labels == ["token", "login", "name"]
        assert struct.unpack_from(">I", safe, 0x84)[0] == 40

    def test_power_off_notice_no_new_labels(self) -> None:
        """The power-off notice shape — an all-zero 0x90 r2c with request
        type 0x00 (``simulator.py`` ``_conninfo_notice`` sends every
        field from 0x20 on zero) — gains no new labels: the zero name
        and IP spans stay zero without an "ip" marker."""
        pkt = bytearray(0x90)
        struct.pack_into("<I", pkt, 0x00, 0x90)
        safe, labels = redact_datagram("control", "r2c", bytes(pkt))
        assert labels == ["token", "name"]
        assert safe[0x64:0x74] == bytes(0x10)
        assert safe[0x84:0x88] == bytes(4)

    def test_status_packet_token_slot_zeroed(self) -> None:
        """The 0x50 status packet shares the control header (§ Status Packet:
        error 0x30, CI-V port 0x42, audio port 0x46, read by
        ``parse_status_response``); the round-1 probe carried live token
        bytes in its 0x1C slot, and masking must keep the ports parseable."""
        pkt = bytearray(0x50)
        struct.pack_into("<I", pkt, 0x00, 0x50)
        struct.pack_into("<I", pkt, 0x1C, 0x12345678)
        struct.pack_into(">H", pkt, 0x42, 50002)
        struct.pack_into(">H", pkt, 0x46, 50003)
        safe, labels = redact_datagram("control", "r2c", bytes(pkt))
        assert labels == ["token"]
        assert struct.pack("<I", 0x12345678) not in safe
        status = parse_status_response(safe)
        assert (status.civ_port, status.audio_port) == (50002, 50003)

    def test_token_reply_zeroed(self) -> None:
        """A 0x40 token reply is radio-originated with the reply marker
        0x14 = 0x02 (requests use 0x01) and the token at 0x1C (§ Token Ack);
        the request-only gate let it reach disk untouched."""
        pkt = bytearray(0x40)
        struct.pack_into("<I", pkt, 0x00, 0x40)
        pkt[0x14] = 0x02  # reply marker, not the 0x01 request marker
        pkt[0x15] = 0x02  # token ack
        struct.pack_into("<I", pkt, 0x1C, 0x12345678)
        safe, labels = redact_datagram("control", "r2c", bytes(pkt))
        assert labels == ["token"]
        assert struct.pack("<I", 0x12345678) not in safe

    def test_plain_civ_packet_untouched(self) -> None:
        pkt = b"\x15\x00\x00\x00" + bytes(0x11)
        safe, labels = redact_datagram("civ", "c2r", pkt)
        assert safe == pkt
        assert labels == []


class TestRecordSession:
    async def test_directions_ports_and_redaction(self, tmp_path) -> None:
        mock, rows = await _record_session(tmp_path, unsolicited=False)

        assert {r["dir"] for r in rows} == {"c2r", "r2c"}
        ports = {r["port"] for r in rows}
        assert {"control", "civ"} <= ports

        # Timestamps are monotonic in file order.
        ts = [r["t"] for r in rows]
        assert ts == sorted(ts)

        # The login packet is on disk only in redacted form.
        login = next(
            r
            for r in rows
            if r["dir"] == "c2r" and len(bytes.fromhex(r["hex"])) == 0x80
        )
        assert login["redacted"] == ["login"]
        assert bytes.fromhex(login["hex"])[0x40:0x70] == bytes(0x30)

        # Neither credential nor the session token appears anywhere in the file.
        blob = "".join(r["hex"] for r in rows)
        assert encode_credentials(_USER).hex() not in blob
        assert encode_credentials(_PASS).hex() not in blob
        assert struct.pack("<I", mock.token).hex() not in blob
        # Token masking was actually exercised (token + conninfo + login rsp).
        token_rows = [r for r in rows if "token" in r.get("redacted", [])]
        assert len(token_rows) >= 3

    async def test_unsolicited_frames_on_timeline(self, tmp_path, caplog) -> None:
        caplog.set_level(logging.DEBUG, logger="rigplane_testkit.icom.simulator")
        _mock, rows = await _record_session(tmp_path, unsolicited=True)
        timeline = _unsolicited_timeline(rows)
        # The mock emits one cmd-0x00 frame on open plus periodic freq reports.
        assert len(timeline) >= 2
        assert [t for t, _ in timeline] == sorted(t for t, _ in timeline)
        assert all(f[4] in (0x00, 0x03) for _, f in timeline)

    async def test_fixed_listen_ports(self, tmp_path, udp_ports) -> None:
        """listen_port=N binds control=N, civ=N+1, audio=N+2, and a full
        client session through the pinned ports still logs in."""
        mock = MockIcomRadio(username=_USER, password=_PASS)
        await mock.start()
        try:
            base = udp_ports.reserve(3)[0]
            recorder = IcomSessionRecorder(
                "127.0.0.1",
                mock.control_port,
                tmp_path / "fixed.jsonl",
                listen_port=base,
            )
            await recorder.start()
            try:
                assert recorder.control_port == base
                assert recorder.civ_port == base + 1
                assert recorder.audio_port == base + 2
                radio = IcomRadio(
                    host="127.0.0.1",
                    port=recorder.control_port,
                    username=_USER,
                    password=_PASS,
                    model="IC-7610",
                )
                with fast_connect():
                    await radio.connect()
                assert radio.connected
                await radio.get_freq()
                await radio.disconnect()
            finally:
                await recorder.stop()
        finally:
            await mock.stop()

    async def test_fixed_upstream_ports(self, tmp_path, udp_ports) -> None:
        """upstream_port=N binds the CI-V upstream socket to N and the
        audio upstream to N+1; the control upstream stays ephemeral."""
        base = udp_ports.reserve(2, host="0.0.0.0")[0]
        recorder = IcomSessionRecorder(
            "127.0.0.1", 1, tmp_path / "upstream.jsonl", upstream_port=base
        )
        await recorder.start()
        try:
            assert recorder._channels["civ"].upstream_port == base
            assert recorder._channels["audio"].upstream_port == base + 1
            control = recorder._channels["control"].upstream_port
            assert control != 0
            assert control not in (base, base + 1)
        finally:
            await recorder.stop()

    async def test_unroutable_radio_target_no_send_errors(self, tmp_path) -> None:
        """Under default settings the radio-facing upstream sockets bind the
        wildcard address, never ``listen_host``: a recorder targeting an
        unroutable host (TEST-NET-1) forwards one client packet with no
        OSError and ``send_errors == 0`` — binding the upstream to the
        (loopback) listen host is the regression this pins."""
        loop = asyncio.get_running_loop()
        out = tmp_path / "unroutable.jsonl"
        recorder = IcomSessionRecorder("192.0.2.1", 50001, out)
        await recorder.start()
        client_transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
        )
        try:
            client_transport.sendto(
                b"\x00" * 0x40, ("127.0.0.1", recorder.control_port)
            )
            await await_until(
                lambda: len(out.read_text().splitlines()) >= 1,
                description="the recorder records the forwarded packet",
            )
            rows = [json.loads(line) for line in out.read_text().splitlines()]
            assert len(rows) == 1  # recorded and forwarded, not dropped
            control = recorder._channels["control"]
            assert control.dropped == 0
            assert control.send_errors == 0
        finally:
            await recorder.stop()
            client_transport.close()

    async def test_guid_pseudonymised_consistently(self, tmp_path) -> None:
        """Both 0x90 records — the radio's conninfo and the client's echo —
        carry the same 16-byte sha256 pseudonym instead of the radio's GUID
        bytes, and both records are marked "guid"."""
        _mock, rows = await _record_session(tmp_path, unsolicited=False)
        conninfos = [r for r in rows if len(bytes.fromhex(r["hex"])) == 0x90]
        radio_rows = [r for r in conninfos if r["dir"] == "r2c"]
        echo_rows = [r for r in conninfos if r["dir"] == "c2r"]
        assert radio_rows and echo_rows
        radio_guid = bytes.fromhex(radio_rows[0]["hex"])[0x20:0x30]
        echo_guid = bytes.fromhex(echo_rows[0]["hex"])[0x20:0x30]
        # The simulator's _guid_conninfo writes bytes(range(0x01, 0x11)).
        radio_original = bytes(range(0x01, 0x11))
        expected = hashlib.sha256(_GUID_SALT + radio_original).digest()[:16]
        assert radio_guid == echo_guid
        assert radio_guid == expected
        assert radio_guid != radio_original
        for row in (radio_rows[0], echo_rows[0]):
            assert "guid" in row["redacted"]


class _SinkProto(asyncio.DatagramProtocol):
    """Collects every datagram it receives (a fake radio endpoint)."""

    def __init__(self) -> None:
        self.received: list[bytes] = []

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.received.append(data)


class TestConninfoPortRewrite:
    async def test_client_conninfo_ports_rewritten_to_upstream(self, tmp_path) -> None:
        """The client's declared CI-V/audio ports (0x7C/0x80, big-endian
        u32 — protocol.md § Conninfo Packet) are rewritten in the forwarded
        copy to the recorder's pre-bound upstream ports; the JSONL record
        of the same packet keeps the client's original bytes."""
        loop = asyncio.get_running_loop()
        radio_transport, radio_proto = await loop.create_datagram_endpoint(
            _SinkProto, local_addr=("127.0.0.1", 0)
        )
        client_transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
        )
        radio_port = radio_transport.get_extra_info("sockname")[1]
        out = tmp_path / "rewrite.jsonl"
        recorder = IcomSessionRecorder("127.0.0.1", radio_port, out)
        await recorder.start()
        try:
            orig = build_conninfo_packet(
                sender_id=1,
                receiver_id=2,
                username=_USER,
                token=0x12345678,
                tok_request=7,
                radio_name="IC-7610",
                mac_address=bytes(6),
                civ_local_port=45555,
                audio_local_port=45556,
            )
            client_transport.sendto(orig, ("127.0.0.1", recorder.control_port))
            await await_until(
                lambda: radio_proto.received,
                timeout=2.0,
                description="the forwarded conninfo reaches the fake radio",
            )
            forwarded = radio_proto.received[0]
            civ_upstream = recorder._channels["civ"].upstream_port
            audio_upstream = recorder._channels["audio"].upstream_port
            assert civ_upstream != 0 and audio_upstream != 0  # bound at start
            assert struct.unpack_from(">I", forwarded, 0x7C)[0] == civ_upstream
            assert struct.unpack_from(">I", forwarded, 0x80)[0] == audio_upstream

            rows = [json.loads(line) for line in out.read_text().splitlines()]
            conn = next(
                r
                for r in rows
                if r["dir"] == "c2r" and len(bytes.fromhex(r["hex"])) == 0x90
            )
            recorded = bytes.fromhex(conn["hex"])
            assert struct.unpack_from(">I", recorded, 0x7C)[0] == 45555
            assert struct.unpack_from(">I", recorded, 0x80)[0] == 45556
        finally:
            await recorder.stop()
            client_transport.close()
            radio_transport.close()


class TestUpstreamOpenGuard:
    async def test_duplicate_status_keeps_first_remote(self, tmp_path, caplog) -> None:
        """A second advertised port must not move an already-learned
        upstream remote (first advertisement wins); it is ignored and
        logged."""
        rec = IcomSessionRecorder("127.0.0.1", 1, tmp_path / "guard.jsonl")
        ch = rec._channels["civ"]
        await ch.open_upstream("127.0.0.1", 0)
        try:
            with caplog.at_level(logging.INFO, logger="rigplane_testkit.icom.recorder"):
                ch.set_upstream_addr("127.0.0.1", 50002)
                ch.set_upstream_addr("127.0.0.1", 50004)  # already learned
                assert ch.upstream_addr == ("127.0.0.1", 50002)
            assert "50004" in caplog.text
        finally:
            ch.close()

    async def test_upstream_ignores_foreign_peers_when_strict(self, tmp_path) -> None:
        """With ``strict_upstream_source=True``, datagrams arriving on an
        upstream socket from any ``(ip, port)`` other than the channel's
        ``upstream_addr`` (or while ``upstream_addr`` is None) are counted in
        ``foreign_dropped`` and neither recorded nor forwarded (MOR-5635)."""
        loop = asyncio.get_running_loop()
        radio_tr, _ = await loop.create_datagram_endpoint(
            _SinkProto, local_addr=("127.0.0.1", 0)
        )
        client_tr, client_proto = await loop.create_datagram_endpoint(
            _SinkProto, local_addr=("127.0.0.1", 0)
        )
        stranger_tr, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
        )
        radio_port = radio_tr.get_extra_info("sockname")[1]
        out = tmp_path / "foreign_strict.jsonl"
        recorder = IcomSessionRecorder(
            "127.0.0.1",
            radio_port,
            out,
            upstream_host="127.0.0.1",
            strict_upstream_source=True,
        )
        await recorder.start()
        try:
            # Teach the recorder its client address on control.
            client_tr.sendto(b"\x01" * 0x10, ("127.0.0.1", recorder.control_port))
            await await_until(
                lambda: recorder._channels["control"].client_addr is not None,
                timeout=2.0,
                description="control listener learned client address",
            )
            # Foreign datagram to control upstream (wrong source port) and to
            # CI-V upstream (upstream_addr not learned yet) must be dropped.
            stranger_tr.sendto(
                b"\x02" * 0x10,
                ("127.0.0.1", recorder._channels["control"].upstream_port),
            )
            stranger_tr.sendto(
                b"\x03" * 0x10,
                ("127.0.0.1", recorder._channels["civ"].upstream_port),
            )
            await await_until(
                lambda: (
                    recorder._channels["control"].foreign_dropped == 1
                    and recorder._channels["civ"].foreign_dropped == 1
                ),
                timeout=2.0,
                description="foreign upstream datagrams dropped",
            )
            # Legitimate reply from the exact radio (ip, port) passes.
            radio_tr.sendto(
                b"\x04" * 0x10,
                ("127.0.0.1", recorder._channels["control"].upstream_port),
            )
            await await_until(
                lambda: len(client_proto.received) == 1,
                timeout=2.0,
                description="radio reply forwarded to client",
            )
            assert client_proto.received == [b"\x04" * 0x10]
            assert recorder._channels["control"].foreign_dropped == 1
            assert recorder._channels["civ"].foreign_dropped == 1
            rows = _read_rows(out)
            r2c_rows = [r for r in rows if r["dir"] == "r2c"]
            assert [r["hex"] for r in r2c_rows] == [(b"\x04" * 0x10).hex()]
        finally:
            await recorder.stop()
            stranger_tr.close()
            client_tr.close()
            radio_tr.close()

    async def test_upstream_default_records_unexpected_source(self, tmp_path) -> None:
        """Default ``strict_upstream_source=False`` preserves real-radio
        capture behaviour: datagrams from an unexpected source port or before
        a stream channel's ``upstream_addr`` is set are still recorded and
        forwarded."""
        loop = asyncio.get_running_loop()
        radio_tr, _ = await loop.create_datagram_endpoint(
            _SinkProto, local_addr=("127.0.0.1", 0)
        )
        client_tr, client_proto = await loop.create_datagram_endpoint(
            _SinkProto, local_addr=("127.0.0.1", 0)
        )
        stranger_tr, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, local_addr=("127.0.0.1", 0)
        )
        radio_port = radio_tr.get_extra_info("sockname")[1]
        out = tmp_path / "foreign_default.jsonl"
        recorder = IcomSessionRecorder("127.0.0.1", radio_port, out)
        await recorder.start()
        try:
            client_tr.sendto(b"\x01" * 0x10, ("127.0.0.1", recorder.control_port))
            await await_until(
                lambda: recorder._channels["control"].client_addr is not None,
                timeout=2.0,
                description="control listener learned client address",
            )
            stranger_tr.sendto(
                b"\x02" * 0x10,
                ("127.0.0.1", recorder._channels["control"].upstream_port),
            )
            stranger_tr.sendto(
                b"\x03" * 0x10,
                ("127.0.0.1", recorder._channels["civ"].upstream_port),
            )
            await await_until(
                lambda: (
                    len(client_proto.received) == 1
                    and len([r for r in _read_rows(out) if r["dir"] == "r2c"]) == 2
                ),
                timeout=2.0,
                description="default recorder kept unexpected upstream datagrams",
            )
            assert client_proto.received == [b"\x02" * 0x10]
            assert recorder._channels["control"].foreign_dropped == 0
            assert recorder._channels["civ"].foreign_dropped == 0
            r2c_rows = [
                (r["port"], r["hex"]) for r in _read_rows(out) if r["dir"] == "r2c"
            ]
            assert set(r2c_rows) == {
                ("control", (b"\x02" * 0x10).hex()),
                ("civ", (b"\x03" * 0x10).hex()),
            }
        finally:
            await recorder.stop()
            stranger_tr.close()
            client_tr.close()
            radio_tr.close()
