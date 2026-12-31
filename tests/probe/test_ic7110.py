"""IC-7110 manual vectors only. No radio identification is inferred from BA."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from rigplane.cli import _probe, _rigs_dir, main, probe_main
from rigplane.commands import build_civ_frame, parse_civ_frame
from rigplane.commands.command_spec import CivCommandSpec
from rigplane.probe.model import ProbeFile
from rigplane.probe.readlist import ReadRequest, build_read_plan
from rigplane.probe.runner import run_probe
from rigplane.profiles.rig_loader import discover_rigs, load_rig


def _core(monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    monkeypatch.setattr(sys, "argv", ["rigplane", "probe", "IC-7110", *options])
    with pytest.raises(SystemExit) as exc:
        main()
    assert isinstance(exc.value.code, int)
    return exc.value.code


@pytest.mark.parametrize("addr", [0xBA, 0xB8])
def test_usb_probe_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    addr: int,
) -> None:
    assert "IC-7110" not in discover_rigs(_rigs_dir())
    out = tmp_path / "result.json"
    sent: list[bytes] = []
    replies = {
        0x19: build_civ_frame(0xE0, addr, 0x19, sub=0, data=b"\x12\x34"),
        0x03: build_civ_frame(0xE0, addr, 3, data=bytes.fromhex("00 40 07 14 00")),
        0x04: build_civ_frame(0xE0, addr, 4, data=b"\x01\x02"),
    }
    scope = build_civ_frame(0xE0, addr, 0x27, sub=0, data=b"\x00\x02\x11\x23")

    class Writer:
        closed = False

        def __init__(self, stream: asyncio.StreamReader) -> None:
            self.stream = stream

        def write(self, frame: bytes) -> None:
            sent.append(frame)
            self.stream.feed_data(frame)
            self.stream.feed_data(build_civ_frame(0xE0, 0x94, 0xFA))
            if len(sent) == 1:
                self.stream.feed_data(scope)
            self.stream.feed_data(b"\xfc" + replies[parse_civ_frame(frame).command])

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    writers: list[Writer] = []

    async def opener(device: str, baudrate: int) -> tuple[asyncio.StreamReader, Writer]:
        assert (device, baudrate) == ("COM5", 115200)
        text = capsys.readouterr().out
        for name in ("USB SEND", "USB Keying (CW)", "USB Keying (RTTY)", "OFF"):
            assert name in text
        assert "never transmits" not in text
        stream = asyncio.StreamReader()
        writers.append(Writer(stream))
        return stream, writers[-1]

    monkeypatch.setattr(_probe, "open_serial_port", opener)
    options = [] if addr == 0xBA else ["--address", hex(addr)]
    assert (
        _core(monkeypatch, "--port", "COM5", "--out", str(out), "--yes", *options) == 0
    )
    assert writers[0].closed
    assert sent == [
        bytes((0xFE, 0xFE, addr, 0xE0)) + bytes.fromhex(body) + b"\xfd"
        for body in ("1900", "03", "04", "03", "04", "1900", "03", "04")
    ]
    report = ProbeFile.from_json(out.read_text())
    assert report.radio.profile == "IC-7110"
    assert not report.radio.identity_matches_profile
    assert [row.reply_hex for row in report.commands] == [
        replies[c].hex() for c in (3, 4, 0x19)
    ]
    assert all(row.outcome == "data" for row in report.commands)
    assert (
        report.snapshot.before
        == report.snapshot.after
        == {"get_freq": replies[3].hex(), "get_mode": replies[4].hex()}
    )
    assert [item.hex for item in report.unsolicited] == [scope.hex()]


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["--port", "COM5", "--checks"],
        ["--port", "COM5", "--include-private"],
        ["--port", "socket://localhost:1234"],
        *[
            ["--port", "COM5", "--address", addr]
            for addr in ("0", "0xe0", "0xfc", "0xfd", "0xfe", "0xff")
        ],
    ],
)
def test_refusal_before_io(
    options: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("no serial open or discovery")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(_probe, "open_serial_port", forbidden)
    monkeypatch.setattr(_probe, "discover_serial_radios", forbidden)
    assert _core(monkeypatch, "--yes", *options) == 2
    assert "No --checks or --include-private" in capsys.readouterr().out


def test_sidecar_rejects_before_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _probe, "open_serial_port", lambda *a, **kw: pytest.fail("serial open")
    )
    assert (
        probe_main(
            ["IC-7110", "--port", "COM5", "--yes"], prog="RigPlanePro radio-probe"
        )
        == 2
    )
    assert "IC-7110" not in _probe.build_probe_parser().format_help()


@pytest.mark.parametrize("name", ["probe/ic7110", "ic7300"])
async def test_declared_only_policy_and_gate(name: str) -> None:
    config = load_rig(_rigs_dir() / f"{name}.toml")
    config = replace(
        config,
        probe_declared_only=True,
        commands={
            "get_band_edges": CivCommandSpec((2,)),
            "get_freq": CivCommandSpec((3,)),
            "get_mode": CivCommandSpec((4,)),
            "get_transceiver_id": CivCommandSpec((0x1C, 0, 1)),
            "get_extra": CivCommandSpec((3, 0)),
        },
    )
    plan = build_read_plan(config)
    assert [i.body for i in plan.asked] == [b"\x02", b"\x03", b"\x04"]
    assert {i.name for i in plan.skipped} == {"get_extra", "get_transceiver_id"}
    sent: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes:
        assert request in (b"\x03", b"\x04")
        sent.append(request)
        return build_civ_frame(
            0xE0,
            config.civ_addr,
            request[0],
            data=b"\x01" if request == b"\x04" else None,
        )

    report = await run_probe(
        config,
        "0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=115200,
        label="",
        include_private=False,
        gap_s=0,
        items=list(plan.asked[1:]),
    )
    assert sent == [b"\x03", b"\x04"] * 3
    assert report.file.skipped == plan.skipped
    assert [row.outcome for row in report.file.commands] == ["malformed", "malformed"]
    assert all(row.reply_hex for row in report.file.commands)
    with pytest.raises(ValueError, match="not in the read list"):
        await run_probe(
            config,
            "0" * 64,
            exchange=exchange,
            port_kind="usb",
            baud=115200,
            label="",
            include_private=False,
            gap_s=0,
            items=[ReadRequest("bad", b"\x1c\x00\x01", "get")],
        )
