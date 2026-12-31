"""IC-7110 declared-only probe: narrow diagnostics, other radios unchanged."""

from __future__ import annotations

import asyncio
import io
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from rigplane.cli import _probe, _rigs_dir, main, probe_main
from rigplane.cli._probe import _civ_exchange
from rigplane.commands import build_civ_frame
from rigplane.commands.command_spec import AbsentCommandSpec, CivCommandSpec
from rigplane.probe import render
from rigplane.probe.checks import ChecksRequest
from rigplane.probe.model import ProbeFile
from rigplane.probe.readlist import ReadRequest, build_read_plan
from rigplane.probe.runner import run_probe
from rigplane.profiles.rig_loader import (
    RigConfig,
    RigLoadError,
    discover_rigs,
    load_rig,
)
from rigplane.testing.timing import VirtualClock

ADDR = 0xBA
FOREIGN = 0x94


class _ScriptReader:
    """StreamReader double playing back scripted chunks in order."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def readuntil(self, separator: bytes) -> bytes:
        chunk = self._chunks.pop(0)
        assert chunk.endswith(separator), chunk
        return chunk


class _RecWriter:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(bytes(data))

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


def _reply(
    command: int,
    addr: int,
    data: bytes | None = None,
    *,
    sub: int | None = None,
    to: int = 0xE0,
) -> bytes:
    return build_civ_frame(to, addr, command, sub=sub, data=data)


async def _declared(addr: int, chunks: list[bytes]) -> tuple[object, _RecWriter]:
    reader = _ScriptReader(chunks)
    writer = _RecWriter()
    return await _civ_exchange(reader, writer, addr, declared_only=True), writer


@pytest.mark.parametrize("fragment", [b"\xfe\xfe\xe0\xba\x03\x00", b"\xfe"])
async def test_truncated_frame_then_valid_reply_in_one_chunk(fragment: bytes) -> None:
    valid = _reply(0x03, ADDR, bytes.fromhex("0040071400"))
    exchange, _ = await _declared(ADDR, [fragment + valid])
    assert await exchange(b"\x03", 1.0) == valid


async def test_noise_byte_before_echo_is_skipped() -> None:
    sent = build_civ_frame(ADDR, 0xE0, 0x03)
    valid = _reply(0x03, ADDR, bytes.fromhex("0040071400"))
    exchange, _ = await _declared(ADDR, [b"\x00" + sent, valid])
    assert await exchange(b"\x03", 1.0) == valid


async def test_foreign_nak_then_correct_reply() -> None:
    foreign = build_civ_frame(0xE0, FOREIGN, 0xFA)
    valid = _reply(0x03, ADDR, bytes.fromhex("0040071400"))
    exchange, _ = await _declared(ADDR, [foreign, valid])
    assert await exchange(b"\x03", 1.0) == valid


async def test_declared_skips_reply_to_other_controller() -> None:
    to_other = _reply(0x03, ADDR, bytes.fromhex("0040071400"), to=0xE1)
    nak_to_other = build_civ_frame(0xE1, ADDR, 0xFA)
    valid = _reply(0x03, ADDR, bytes.fromhex("0040071400"))
    exchange, _ = await _declared(ADDR, [to_other, nak_to_other, valid])
    assert await exchange(b"\x03", 1.0) == valid


async def test_declared_skips_oversized_frame() -> None:
    oversized = build_civ_frame(0xE0, ADDR, 0x19, sub=0, data=bytes(1100))
    valid = _reply(0x19, ADDR, b"\x12\x34", sub=0)
    exchange, _ = await _declared(ADDR, [oversized, valid])
    assert await exchange(b"\x19\x00", 1.0) == valid


async def test_declared_returns_damaged_chunk_unchanged() -> None:
    damaged = b"\x00\x01\x02\xfd"
    exchange, _ = await _declared(ADDR, [damaged])
    assert await exchange(b"\x03", 1.0) == damaged


async def test_declared_skips_fragment_cut_by_collision() -> None:
    valid = _reply(0x03, ADDR, bytes.fromhex("0040071400"))
    exchange, _ = await _declared(ADDR, [b"\xfe\xfe\xfc\xfd", valid])
    assert await exchange(b"\x03", 1.0) == valid


@pytest.mark.timeout(5)
async def test_stream_of_foreign_frames_ends_at_deadline(
    virtual_clock: VirtualClock,
) -> None:
    reader = asyncio.StreamReader()
    exchange = await _civ_exchange(reader, _RecWriter(), ADDR, declared_only=True)
    foreign = build_civ_frame(0xE0, 0xE1, 0xFA)
    loop = asyncio.get_running_loop()
    for at in (0.1, 0.2, 0.3, 0.4):
        loop.call_later(at, reader.feed_data, foreign)
    task = asyncio.create_task(exchange(b"\x03", 0.5))
    await virtual_clock.elapse(0.5)
    assert task.done() and task.result() is None


async def test_broadcast_from_probed_radio_is_unsolicited() -> None:
    config = load_rig(_rigs_dir() / "probe" / "ic7110.toml")
    replies = {
        0x03: _reply(0x03, ADDR, bytes.fromhex("0040071400")),
        0x04: _reply(0x04, ADDR, b"\x01\x02"),
        0x19: _reply(0x19, ADDR, b"\x12\x34", sub=0),
    }
    broadcast_nak = build_civ_frame(0x00, ADDR, 0xFA)
    reader = asyncio.StreamReader()

    class Radio(_RecWriter):
        def write(self, data: bytes) -> None:
            super().write(data)
            reader.feed_data(broadcast_nak + replies[data[4]])

    report = await run_probe(
        config,
        "0" * 64,
        exchange=await _civ_exchange(reader, Radio(), ADDR, declared_only=True),
        port_kind="usb",
        baud=115200,
        label="",
        include_private=False,
        gap_s=0,
    )
    assert [row.outcome for row in report.file.commands] == ["data"] * 3
    assert {item.hex for item in report.file.unsolicited} == {broadcast_nak.hex()}


@pytest.mark.parametrize("bad_freq", ["00400f1400", "00400714", "004007140000"])
async def test_wrong_width_and_non_bcd_replies_are_malformed(bad_freq: str) -> None:
    config = load_rig(_rigs_dir() / "probe" / "ic7110.toml")
    short_freq = _reply(0x03, ADDR, bytes.fromhex("00400714"))
    main_pass_freq = _reply(0x03, ADDR, bytes.fromhex(bad_freq))
    short_mode = _reply(0x04, ADDR, b"\x01")
    empty_ident = _reply(0x19, ADDR, sub=0)
    script = [
        empty_ident,
        short_freq,
        short_mode,
        main_pass_freq,
        short_mode,
        empty_ident,
        short_freq,
        short_mode,
    ]

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        return script.pop(0)

    report = await run_probe(
        config,
        "0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=115200,
        label="",
        include_private=False,
        gap_s=0,
    )
    assert [row.outcome for row in report.file.commands] == ["malformed"] * 3
    assert all(row.reply_hex for row in report.file.commands)


async def test_declared_only_plan_has_no_cmd29_borrowed_or_unknown() -> None:
    base = load_rig(_rigs_dir() / "ic7610.toml")
    sibling = load_rig(_rigs_dir() / "ic7300.toml")
    config = replace(
        base,
        probe_declared_only=True,
        cmd29_routes=((0x03, None),),
        commands={
            "get_freq": CivCommandSpec((0x03,)),
            "get_mode": CivCommandSpec((0x04,)),
            "get_transceiver_id": CivCommandSpec((0x19, 0x00)),
            "get_band_edges": CivCommandSpec((0x02,)),
            "get_rf_gain": AbsentCommandSpec("IC-7610 manual: no RF gain read"),
        },
    )
    plan = build_read_plan(config, siblings=[sibling])
    assert [item.body for item in plan.asked] == [b"\x03", b"\x04", b"\x19\x00"]
    assert {item.kind for item in plan.asked} == {"get"}
    assert all(item.expected == "present" for item in plan.asked)
    assert not any(item.name.startswith("unknown:") for item in plan.asked)
    assert not any(item.name.startswith("cmd29:") for item in plan.asked)
    assert {item.name for item in plan.skipped} == {"get_band_edges", "get_rf_gain"}


async def test_declared_only_skips_undeclared_transceiver_id() -> None:
    base = load_rig(_rigs_dir() / "ic7610.toml")
    config = replace(
        base,
        probe_declared_only=True,
        commands={
            "get_band_edges": CivCommandSpec((0x02,)),
            "get_freq": CivCommandSpec((0x03,)),
            "get_mode": CivCommandSpec((0x04,)),
            "get_transceiver_id": CivCommandSpec((0x1C, 0, 1)),
            "get_extra": CivCommandSpec((0x03, 0)),
        },
    )
    plan = build_read_plan(config)
    assert [item.body for item in plan.asked] == [b"\x03", b"\x04"]
    assert {item.name for item in plan.skipped} == {
        "get_band_edges",
        "get_extra",
        "get_transceiver_id",
    }

    sent: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes:
        assert request is not None
        sent.append(request)
        return build_civ_frame(
            0xE0,
            config.civ_addr,
            request[0],
            data=b"\x01" if request == b"\x04" else None,
        )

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
    # Identity sent nothing, the first snapshot its two reads, the item nothing.
    assert sent == [b"\x03", b"\x04"]


def _load_with_probe(tmp_path: Path, name: str, extra: str = "") -> RigConfig:
    for shared in _rigs_dir().glob("_*.toml"):
        (tmp_path / shared.name).write_bytes(shared.read_bytes())
    path = tmp_path / f"{name}.toml"
    path.write_text(
        (_rigs_dir() / f"{name}.toml").read_text(encoding="utf-8") + extra,
        encoding="utf-8",
    )
    return load_rig(path)


ASK_CHECK = """
[probe]
[[probe.checks]]
id = "display-check"
title = "Display check"
explain_what = "Asks one question."
explain_after = "Changes nothing."
[[probe.checks.steps]]
kind = "ask"
question = "Do you see it?"
"""


def test_declared_only_string_is_a_type_error(tmp_path: Path) -> None:
    with pytest.raises(RigLoadError, match="declared_only must be a bool"):
        _load_with_probe(tmp_path, "ic7610", '\n[probe]\ndeclared_only = "false"\n')


def test_declared_only_string_is_a_type_error_next_to_checks(
    tmp_path: Path,
) -> None:
    extra = ASK_CHECK.replace("[probe]", '[probe]\ndeclared_only = "false"', 1)
    with pytest.raises(RigLoadError, match="declared_only must be a bool"):
        _load_with_probe(tmp_path, "ic7610", extra)


def test_declared_only_with_checks_is_refused(tmp_path: Path) -> None:
    extra = ASK_CHECK.replace("[probe]", "[probe]\ndeclared_only = true", 1)
    with pytest.raises(RigLoadError, match="requires CI-V without write checks"):
        _load_with_probe(tmp_path, "ic7610", extra)


async def _agree(check: object, originals: object) -> bool:
    return True


async def _answer_yes(question: str) -> str | None:
    return "yes"


async def test_run_probe_refuses_checks_and_private_for_declared(
    tmp_path: Path,
) -> None:
    config = load_rig(_rigs_dir() / "probe" / "ic7110.toml")
    request = ChecksRequest(
        consent=_agree, ask=_answer_yes, journal_path=tmp_path / "j.json"
    )

    async def never(request: bytes | None, timeout: float) -> bytes | None:
        raise AssertionError("no bytes may go out")

    with pytest.raises(ValueError, match="Declared-only"):
        await run_probe(
            config,
            "0" * 64,
            exchange=never,
            port_kind="usb",
            baud=115200,
            label="",
            include_private=False,
            gap_s=0,
            checks=request,
        )
    with pytest.raises(ValueError, match="Declared-only"):
        await run_probe(
            config,
            "0" * 64,
            exchange=never,
            port_kind="usb",
            baud=115200,
            label="",
            include_private=True,
            gap_s=0,
        )


async def test_ordinary_profile_with_checks_reaches_first_check(
    tmp_path: Path,
) -> None:
    config = _load_with_probe(tmp_path, "ic7300", ASK_CHECK)
    assert not config.probe_declared_only

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request is None:
            return None
        return build_civ_frame(0xE0, config.civ_addr, 0xFA)

    request = ChecksRequest(
        consent=_agree, ask=_answer_yes, journal_path=tmp_path / "j.json"
    )
    report = await run_probe(
        config,
        "0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=config.default_baud,
        label="",
        include_private=False,
        gap_s=0,
        timeout_s=0.2,
        checks=request,
    )
    assert report.file.mode == "read+checks"
    assert [record.status for record in report.file.checks] == ["ran"]


def _core(monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    monkeypatch.setattr(sys, "argv", ["rigplane", "probe", "IC-7110", *options])
    with pytest.raises(SystemExit) as exc:
        main()
    assert isinstance(exc.value.code, int)
    return exc.value.code


@pytest.mark.parametrize("addr", [0xBA, 0xB8])
def test_declared_probe_closing_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    addr: int,
) -> None:
    assert "IC-7110" not in discover_rigs(_rigs_dir())
    out = tmp_path / "result.json"
    sent: list[bytes] = []
    replies = {
        0x19: _reply(0x19, addr, b"\x12\x34", sub=0),
        0x03: _reply(0x03, addr, bytes.fromhex("0040071400")),
        0x04: _reply(0x04, addr, b"\x01\x02"),
    }
    scope = build_civ_frame(0xE0, addr, 0x27, sub=0, data=b"\x00\x02\x11\x23")

    class Writer:
        closed = False

        def __init__(self, stream: asyncio.StreamReader) -> None:
            self.stream = stream

        def write(self, frame: bytes) -> None:
            sent.append(frame)
            self.stream.feed_data(frame)
            self.stream.feed_data(build_civ_frame(0xE0, FOREIGN, 0xFA))
            if len(sent) == 1:
                self.stream.feed_data(scope)
            command = int.from_bytes(frame[4:5], "big")
            self.stream.feed_data(b"\xfc" + replies[command])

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
    text = capsys.readouterr().out
    assert "Keep the file" in text
    assert "short summary" in text
    assert "Nothing was uploaded" not in text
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


def test_warning_is_flushed_before_the_port_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(written, encoding="utf-8"))
    seen: list[str] = []

    async def opener(device: str, baudrate: int) -> tuple[object, object]:
        seen.append(written.getvalue().decode())
        raise OSError("no port in this test")

    monkeypatch.setattr(_probe, "open_serial_port", opener)
    assert _core(monkeypatch, "--port", "COM5", "--yes") != 0
    assert len(seen) == 1
    assert "USB SEND" in seen[0]


def test_ordinary_probe_closing_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "result.json"
    addr = 0x94

    class Writer:
        def __init__(self, stream: asyncio.StreamReader) -> None:
            self.stream = stream

        def write(self, frame: bytes) -> None:
            self.stream.feed_data(frame)
            self.stream.feed_data(build_civ_frame(0xE0, addr, 0xFA))

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            pass

    async def fixed_opener(
        device: str, baudrate: int
    ) -> tuple[asyncio.StreamReader, Writer]:
        assert device == "COM5"
        stream = asyncio.StreamReader()
        return stream, Writer(stream)

    monkeypatch.setattr(_probe, "open_serial_port", fixed_opener)
    # The replies are faked, so the pause between reads only costs time here.
    monkeypatch.setattr(_probe, "execute", partial(_probe.execute, gap_s=0.0))
    monkeypatch.setattr(
        sys,
        "argv",
        ["rigplane", "probe", "IC-7300", "--port", "COM5", "--out", str(out), "--yes"],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert "Nothing was uploaded" in text
    assert "Keep the file" not in text
    report = ProbeFile.from_json(out.read_text())
    assert report.radio.profile == "IC-7300"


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


def test_core_help_names_ic7110_usb_keying(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["rigplane", "probe", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    core_help = " ".join(capsys.readouterr().out.split())
    assert "IC-7110" in core_help
    assert "does not transmit" not in core_help
    assert "and key the radio" in core_help
    assert "DTR" in core_help and "RTS" in core_help
    assert "USB SEND" in core_help and "OFF" in core_help
    assert "IC-7110" not in render.probe_help()
    assert "IC-7110" not in _probe.build_probe_parser().format_help()
