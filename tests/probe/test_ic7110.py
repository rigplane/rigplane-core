"""IC-7110 manual vectors only. No radio identification is inferred from BA."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from rigplane.cli import _probe, _rigs_dir
from rigplane.probe.model import ProbeFile
from rigplane.profiles.rig_loader import discover_rigs


def test_usb_probe_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "IC-7110" not in discover_rigs(_rigs_dir())
    out = tmp_path / "result.json"
    sent: list[bytes] = []
    replies = {
        b"\x19\x00": b"\x12\x34",  # synthetic, never an expected model token
        b"\x03": bytes.fromhex("00 40 07 14 00"),
        b"\x04": bytes.fromhex("01 02"),
    }

    class Writer:
        closed = False

        def __init__(self, stream: asyncio.StreamReader) -> None:
            self.stream = stream

        def write(self, frame: bytes) -> None:
            sent.append(frame)
            body = frame[4:-1]
            self.stream.feed_data(frame)  # USB echo
            self.stream.feed_data(b"\xfe\xfe\xe0\x94\xfa\xfd")  # other station
            self.stream.feed_data(b"\xfe\xfe\xe0\xba" + body + replies[body] + b"\xfd")

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    writers: list[Writer] = []

    async def opener(device: str, baudrate: int) -> tuple[asyncio.StreamReader, Writer]:
        assert (device, baudrate) == ("COM5", 115200)
        stream = asyncio.StreamReader()
        writers.append(Writer(stream))
        return stream, writers[-1]

    monkeypatch.setattr(_probe, "open_serial_port", opener)
    args = _probe.build_probe_parser().parse_args(
        ["ic-7110", "--port", "COM5", "--out", str(out), "--yes"]
    )
    assert _probe.run(args) == 0
    assert writers[0].closed
    assert set(sent) == {b"\xfe\xfe\xba\xe0" + body + b"\xfd" for body in replies}
    report = ProbeFile.from_json(out.read_text())
    assert report.radio.profile == "IC-7110"
    assert not report.radio.identity_matches_profile
    assert {row.name for row in report.commands} == {
        "get_freq",
        "get_mode",
        "get_transceiver_id",
    }
    assert all(row.outcome == "data" for row in report.commands)


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["--port", "COM5", "--checks"],
        ["--port", "COM5", "--include-private"],
        ["--port", "COM5", "--address", "0"],
        ["--port", "socket://localhost:1234"],
    ],
)
def test_refusal_before_io(options: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("no serial open or discovery")

    monkeypatch.setattr(_probe, "open_serial_port", forbidden)
    monkeypatch.setattr(_probe, "discover_serial_radios", forbidden)
    args = _probe.build_probe_parser().parse_args(["IC-7110", "--yes", *options])
    assert _probe.run(args) == 2


async def test_wire_guard_rejects_other_bodies() -> None:
    # No writer is needed: fail before the write, even if the plan changes.
    exchange = await _probe._civ_exchange(
        asyncio.StreamReader(), None, 0xBA, probe_only=True
    )
    for request in (b"\x1c\x00\x01", b"\x05", b"\x03\x00", b"\x29\x00\x03", b"\xff"):
        with pytest.raises(OSError, match="undocumented"):
            await exchange(request, 0.1)
