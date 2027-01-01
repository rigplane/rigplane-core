"""Runner behavior against the repo simulators (MOR-4464 PR A).

Yaesu runs go through ``FakeCatRadio`` over a real ``socket://`` serial
open; CI-V runs go through ``CivSerialFake`` with the production open.
Unit-level fault cases use tiny scripted exchanges so the run stays fast.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

# The production serial exchanges: the runner tests exercise the same
# implementations the CLI wires to the port, not private copies.
from rigplane.cli._probe import _civ_exchange, _yaesu_exchange
from rigplane.commands import (
    CONTROLLER_ADDR,
    build_civ_frame,
    build_cmd29_frame,
)
from rigplane.core.serial_open import open_serial_port
from rigplane.profiles.rig_loader import RigConfig, load_rig
from rigplane.probe import runner
from rigplane.probe.readlist import build_allowed_bodies, build_read_plan
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.yaesu import FakeCatRadio

REPO_ROOT = Path(__file__).resolve().parents[2]
RIGS_DIR = REPO_ROOT / "rigs"

GAP = 0.0
TIMEOUT = 2.0
SHORT_TIMEOUT = 0.05
YAESU_BAUD = 38400
CIV_BAUD = 115200


def _load(name: str) -> RigConfig:
    return load_rig(RIGS_DIR / f"{name}.toml")


def _subset(config: RigConfig, *names: str) -> list:
    wanted = set(names)
    return [item for item in build_read_plan(config).asked if item.name in wanted]


def _nak_frame(civ_addr: int) -> bytes:
    return build_civ_frame(civ_addr, CONTROLLER_ADDR, 0xFA)


def _nak_except(
    seen: list[bytes],
    special: dict[bytes, list[bytes | None]],
    *,
    addr: int,
) -> runner.Exchange:
    """Scripted CI-V exchange: NAK everything except queued *special* reads.

    Identity and snapshot phases consume from the same exchange, so every
    non-targeted read gets an immediate NAK (fast, and a settled row);
    targeted reads drain their queue across the request and its
    continuations, then fall silent.
    """
    nak = build_civ_frame(CONTROLLER_ADDR, addr, 0xFA)
    pending: list[bytes | None] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        nonlocal pending
        if request is not None:
            seen.append(request)
            pending = list(special.get(request, []))
            if pending:
                chunk = pending.pop(0)
                return chunk
            return nak
        if pending:
            return pending.pop(0)
        return None

    return exchange


async def test_stale_menu_reply_is_not_taken_as_the_answer() -> None:
    # MOR-4464 finding 3: a delayed reply to another menu item must not
    # answer this read; the correct reply still settles the row.
    config = _load("ic7300")
    addr = config.civ_addr
    stale = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x1A, sub=0x05, data=bytes.fromhex("000301")
    )
    correct = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x1A, sub=0x05, data=bytes.fromhex("000201")
    )
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_nak_except(
            seen, {bytes.fromhex("1a050002"): [stale, correct]}, addr=addr
        ),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=_subset(config, "get_ssb_rx_bass"),
    )
    assert [row.outcome for row in report.file.commands] == ["data"]
    assert report.file.commands[0].reply_hex == correct.hex()
    assert [row.hex for row in report.file.unsolicited] == [stale.hex()]


async def test_wrong_receiver_reply_is_not_taken_as_the_answer() -> None:
    # MOR-4464 finding 3: a wrapped MAIN reply must not answer a SUB read.
    config = _load("ic7610")
    addr = config.civ_addr
    main_reply = build_cmd29_frame(
        CONTROLLER_ADDR,
        addr,
        0x14,
        sub=0x01,
        data=bytes.fromhex("0010"),
        receiver=0x00,
    )
    sub_reply = build_cmd29_frame(
        CONTROLLER_ADDR,
        addr,
        0x14,
        sub=0x01,
        data=bytes.fromhex("0010"),
        receiver=0x01,
    )
    items = [
        item
        for item in build_read_plan(config).asked
        if item.name == "cmd29:get_af_level:1"
    ]
    assert len(items) == 1
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_nak_except(
            seen, {bytes.fromhex("29011401"): [main_reply, sub_reply]}, addr=addr
        ),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=items,
    )
    assert [row.outcome for row in report.file.commands] == ["data"]
    assert report.file.commands[0].reply_hex == sub_reply.hex()
    assert [row.hex for row in report.file.unsolicited] == [main_reply.hex()]


async def test_plain_reply_to_wrapped_request_is_left_unsolicited() -> None:
    # MOR-4464 finding 3: the shared matcher cannot attribute an
    # unwrapped reply to a wrapped read (the receiver is unknown), so the
    # frame stays unsolicited instead of answering either receiver.
    config = _load("ic7610")
    addr = config.civ_addr
    plain = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x14, sub=0x01, data=bytes.fromhex("0010")
    )
    items = [
        item
        for item in build_read_plan(config).asked
        if item.name == "cmd29:get_af_level:0"
    ]
    assert len(items) == 1
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_nak_except(seen, {bytes.fromhex("29001401"): [plain]}, addr=addr),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=items,
    )
    assert [row.outcome for row in report.file.commands] == ["unsolicited"]
    assert report.file.commands[0].reply_hex is None
    assert [row.hex for row in report.file.unsolicited] == [plain.hex()]


async def _run_yaesu(
    config: RigConfig, radio: FakeCatRadio, **kwargs
) -> runner.ProbeRun:
    reader, writer = await open_serial_port(radio.device_url, baudrate=YAESU_BAUD)
    try:
        return await runner.run_probe(
            config,
            config_toml_sha256="0" * 64,
            exchange=await _yaesu_exchange(reader, writer),
            port_kind="usb",
            baud=YAESU_BAUD,
            label="",
            include_private=False,
            gap_s=GAP,
            timeout_s=TIMEOUT,
            **kwargs,
        )
    finally:
        writer.close()


async def test_all_data_run_yaesu_ft991a() -> None:
    # Scripted: FakeCatRadio requires commands the FT-991A profile does
    # not declare (get_powerstat, get_if_status), so the 991A pass is
    # covered here and the live-fake pass below stays on the FTX-1.
    config = _load("ft991a")
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        if request == b"ID;":
            return b"ID0670;"
        return b"?;"

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
    )
    items = list(build_read_plan(config).asked)
    assert seen
    assert len(report.file.commands) == len(items)
    assert report.aborted is None
    assert {row.outcome for row in report.file.commands} <= {"data", "refused"}
    assert report.file.radio.identity_matches_profile is True
    assert report.file.radio.identity_reported.parsed == "0670"
    assert report.file.unsolicited == ()


async def test_all_data_run_yaesu_ftx1() -> None:
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1", frequency_hz=7_074_000)
    await radio.start()
    try:
        report = await _run_yaesu(config, radio)
    finally:
        await radio.stop()
    items = list(build_read_plan(config).asked)
    assert len(report.file.commands) == len(items)
    assert report.aborted is None
    assert report.file.radio.identity_reported.parsed == "0840"
    assert radio.frequency_hz == 7_074_000


async def test_all_data_run_civ_ic7300() -> None:
    config = _load("ic7300")
    fake = CivSerialFake(model="IC-7300", echo=False)
    reader, writer = await open_serial_port(
        "ic7300", baudrate=CIV_BAUD, opener=fake.opener
    )
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=await _civ_exchange(reader, writer, config.civ_addr),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
    )
    assert report.aborted is None
    assert report.file.commands
    assert {row.outcome for row in report.file.commands} <= {"data", "refused"}
    assert report.file.radio.identity_matches_profile is True


async def test_all_data_run_civ_g7250() -> None:
    # LIVE G7250 2026-11-09 (MOR-4352): the 19 00 reply payload is the
    # echoed asked address byte; 0x1D 0x19 answers 72 50.
    config = _load("g7250")
    fake = CivSerialFake(model="G7250", model_id=b"\xa0", echo=False)
    reader, writer = await open_serial_port(
        "g7250", baudrate=CIV_BAUD, opener=fake.opener
    )
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=await _civ_exchange(reader, writer, config.civ_addr),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
    )
    assert report.aborted is None
    assert report.file.commands
    assert report.file.radio.identity_matches_profile is True


async def test_refused_and_silent_keep_the_run_going() -> None:
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1")
    radio.reject("KS")
    await radio.start()
    try:
        report = await _run_yaesu(
            config, radio, items=_subset(config, "get_freq", "get_keyer_speed")
        )
    finally:
        await radio.stop()
    by_name = {row.name: row for row in report.file.commands}
    assert by_name["get_freq"].outcome == "data"
    assert by_name["get_keyer_speed"].outcome == "refused"
    assert report.aborted is None


async def test_silent_radio_stops_before_the_main_pass() -> None:
    # MOR-4464 finding 5: identity and snapshot silence counts toward
    # the stop, so a fully silent radio never reaches the main pass.
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1")
    await radio.start()
    try:
        radio.silence(30.0)
        reader, writer = await open_serial_port(radio.device_url, baudrate=YAESU_BAUD)
        try:
            report = await runner.run_probe(
                config,
                config_toml_sha256="0" * 64,
                exchange=await _yaesu_exchange(reader, writer),
                port_kind="usb",
                baud=YAESU_BAUD,
                label="",
                include_private=False,
                gap_s=GAP,
                timeout_s=SHORT_TIMEOUT,
                items=_subset(config, "get_freq"),
            )
        finally:
            writer.close()
    finally:
        await radio.stop()
    assert [row.outcome for row in report.file.commands] == []
    assert report.aborted == runner.SILENT_ABORT_MESSAGE


async def test_five_silent_in_a_row_aborts_with_plain_message() -> None:
    # MOR-4464 finding 5: the stop already fires inside the snapshot
    # phase (identity plus four snapshot reads), so the main pass never
    # runs on a fully silent radio.
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1")
    await radio.start()
    try:
        radio.silence(30.0)
        reader, writer = await open_serial_port(radio.device_url, baudrate=YAESU_BAUD)
        try:
            report = await runner.run_probe(
                config,
                config_toml_sha256="0" * 64,
                exchange=await _yaesu_exchange(reader, writer),
                port_kind="usb",
                baud=YAESU_BAUD,
                label="",
                include_private=False,
                gap_s=GAP,
                timeout_s=SHORT_TIMEOUT,
            )
        finally:
            writer.close()
    finally:
        await radio.stop()
    assert [row.outcome for row in report.file.commands] == []
    assert report.aborted == runner.SILENT_ABORT_MESSAGE


async def test_garbled_reply_is_malformed_and_does_not_abort() -> None:
    # KS is not a snapshot read, so the one-shot garble lands on the pass row.
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1")
    await radio.start()
    radio.garble_next_reply("KS")
    try:
        report = await _run_yaesu(
            config, radio, items=_subset(config, "get_keyer_speed", "get_id")
        )
    finally:
        await radio.stop()
    by_name = {row.name: row for row in report.file.commands}
    assert by_name["get_keyer_speed"].outcome == "malformed"
    assert by_name["get_id"].outcome == "data"
    assert report.aborted is None


async def test_unsolicited_push_is_recorded_and_run_continues() -> None:
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1")
    await radio.start()
    # The TX push cannot be mistaken for the get_freq answer, so it is
    # recorded as unsolicited and the run reads the real answer next.
    radio.auto_info_burst_on_next_request("TX")
    try:
        report = await _run_yaesu(
            config, radio, items=_subset(config, "get_freq", "get_id")
        )
    finally:
        await radio.stop()
    assert [row.text for row in report.file.unsolicited] == ["TX0;"]
    assert {row.name: row.outcome for row in report.file.commands} == {
        "get_freq": "data",
        "get_id": "data",
    }
    assert report.aborted is None


def _scripted_yaesu(
    answers: dict[bytes, list[bytes | None]],
    seen: list[bytes],
) -> runner.Exchange:
    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        queue = answers.get(request, [b"?;"])
        return queue.pop(0) if queue else b"?;"

    return exchange


async def test_snapshot_diff_is_reported() -> None:
    config = _load("ftx1")
    seen: list[bytes] = []
    answers: dict[bytes, list[bytes | None]] = {
        b"ID;": [b"ID0840;"],
        # before-snapshot, pass, after-snapshot: the frequency moved mid-run.
        b"FA;": [b"FA14074000;", b"FA14075000;", b"FA14075000;"],
    }
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_scripted_yaesu(answers, seen),
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
        items=_subset(config, "get_freq"),
    )
    assert report.file.snapshot.before["get_freq"] == "FA14074000;"
    assert report.file.snapshot.after["get_freq"] == "FA14075000;"
    assert report.file.snapshot.changed == ["get_freq"]


async def test_private_reads_not_sent_by_default() -> None:
    config = _load("ftx1")
    radio = FakeCatRadio(profile="ftx1")
    await radio.start()
    try:
        report = await _run_yaesu(config, radio)
    finally:
        await radio.stop()
    sent = list(radio.commands)
    assert sent
    assert not [line for line in sent if line.startswith(("MR", "MT"))]
    assert report.file.private_reads_included is False


async def test_private_reads_sent_with_the_flag() -> None:
    config = _load("ftx1")
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_scripted_yaesu({}, seen),
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=True,
        gap_s=GAP,
        timeout_s=TIMEOUT,
    )
    assert b"MR00001;" in seen
    assert b"MT00001;" in seen
    assert report.file.private_reads_included is True


async def test_transport_error_ends_the_run() -> None:
    # MOR-4464 finding 5: a break in the before snapshot stops the run
    # before the main pass; nothing more is sent.
    config = _load("ftx1")

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request == b"ID;":
            return b"ID0840;"
        raise OSError("device is gone")

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
        items=_subset(config, "get_freq", "get_id"),
    )
    assert [row.outcome for row in report.file.commands] == []
    assert report.aborted is not None


def _name_counts(names) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    return counts


async def test_silence_aborted_file_names_every_declared_read_once() -> None:
    # MOR-4464 finding 6: reads never attempted go to skipped with the
    # run_aborted reason, and the file carries silence_stop termination.
    from rigplane.probe.model import ProbeFile

    config = _load("ftx1")
    plan = build_read_plan(config)
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request is not None:
            seen.append(request)
        return None

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
    )
    assert report.aborted == runner.SILENT_ABORT_MESSAGE
    file = ProbeFile.from_json(report.file.to_json())
    assert file.termination.status == "silence_stop"
    assert file.termination.detail == runner.SILENT_ABORT_MESSAGE
    assert _name_counts(
        [row.name for row in file.commands] + [entry.name for entry in file.skipped]
    ) == _name_counts(
        [item.name for item in plan.asked] + [entry.name for entry in plan.skipped]
    )
    aborted = [entry for entry in file.skipped if entry.reason == "run_aborted"]
    assert aborted
    assert all(entry.detail for entry in aborted)
    assert all(entry.request_hex for entry in aborted)


async def test_transport_aborted_file_names_every_declared_read_once() -> None:
    # MOR-4464 finding 6: a break in the main pass records the
    # transport_error row, skips the rest as run_aborted, and carries
    # transport_error termination.
    from rigplane.probe.model import ProbeFile
    from rigplane.probe.readlist import snapshot_names

    config = _load("g7250")
    siblings = _sibling_configs()
    plan = build_read_plan(config, siblings=siblings)
    produced = {item.name for item in plan.asked}
    snap = set(snapshot_names(config, produced))
    target = next(item for item in plan.asked if item.name not in snap)
    addr = config.civ_addr
    addr_echo = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x19, sub=0x00, data=bytes((addr,))
    )
    model_frame = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x1D, data=bytes.fromhex("197250")
    )
    nak = _nak_frame(addr)
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        if request == target.body:
            raise OSError("device is gone")
        if request == b"\x19\x00":
            return addr_echo
        if request == b"\x1d\x19":
            return model_frame
        return nak

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        siblings=siblings,
    )
    assert report.aborted is not None and "Transport error" in report.aborted
    file = ProbeFile.from_json(report.file.to_json())
    assert file.termination.status == "transport_error"
    assert file.termination.detail == report.aborted
    assert _name_counts(
        [row.name for row in file.commands] + [entry.name for entry in file.skipped]
    ) == _name_counts(
        [item.name for item in plan.asked] + [entry.name for entry in plan.skipped]
    )
    broken = [row for row in file.commands if row.outcome == "transport_error"]
    assert len(broken) == 1 and broken[0].name == target.name
    assert any(entry.reason == "run_aborted" for entry in file.skipped)


async def _paced_run(config, exchange, *, gap_s: float, **kwargs):
    """Run the probe with the sleep calls recorded; returns (report, delays)."""
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    with patch("asyncio.sleep", side_effect=fake_sleep):
        report = await runner.run_probe(
            config,
            config_toml_sha256="0" * 64,
            exchange=exchange,
            port_kind="usb",
            baud=YAESU_BAUD,
            label="",
            include_private=False,
            gap_s=gap_s,
            timeout_s=SHORT_TIMEOUT,
            **kwargs,
        )
    return report, delays


async def test_fully_silent_radio_sends_exactly_five_requests() -> None:
    # MOR-4464 finding 5: identity plus snapshot reads count toward the
    # five-silence stop, and nothing more is sent afterwards.
    config = _load("ftx1")
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request is not None:
            seen.append(request)
        return None

    report, delays = await _paced_run(config, exchange, gap_s=0.25)
    assert seen == [b"ID;", b"IF;", b"FA;", b"MD0;", b"ST;"]
    assert delays == [0.25] * 5
    assert report.aborted == runner.SILENT_ABORT_MESSAGE
    assert [row.outcome for row in report.file.commands] == []


async def test_answering_radio_paces_every_send() -> None:
    # MOR-4464 finding 5: one gap before every transmitted read: identity,
    # before snapshot, main pass and after snapshot alike.
    from rigplane.probe.readlist import build_read_plan

    config = _load("ftx1")
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        if request == b"ID;":
            return b"ID0840;"
        return request[:-1] + b"0;"

    report, delays = await _paced_run(config, exchange, gap_s=0.25)
    asked = len(build_read_plan(config).asked)
    assert report.aborted is None
    assert seen == (
        [b"ID;", b"IF;", b"FA;", b"MD0;", b"ST;", b"TX;", b"PS;", b"AI;"]
        + [item.body for item in build_read_plan(config).asked]
        + [b"IF;", b"FA;", b"MD0;", b"ST;", b"TX;", b"PS;", b"AI;"]
    )
    assert len(seen) == 1 + 7 + asked + 7
    assert delays == [0.25] * len(seen)


async def test_silence_mid_pass_stops_before_the_after_snapshot() -> None:
    # MOR-4464 finding 5: silence starting in the middle of the main pass
    # stops the run; the after snapshot is never sent.
    config = _load("ftx1")
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        if request == b"ID;":
            return b"ID0840;"
        if request == b"FA;":
            return b"FA14074000;"
        if request == b"MD0;":
            return b"?;"
        if request == b"KS;":
            return None
        if request in {b"ST;", b"TX;", b"PS;", b"AI;"} and seen.count(request) > 1:
            # The snapshot answers stand; the main pass below goes silent.
            return None
        return request[:-1] + b"0;"

    items = _subset(
        config,
        "get_freq",
        "get_keyer_speed",
        "get_mode",
        "get_split",
        "get_ptt",
        "get_powerstat",
        "get_auto_info",
    )
    report, delays = await _paced_run(config, exchange, gap_s=0.25, items=items)
    assert seen == [
        b"ID;",
        b"IF;",
        b"FA;",
        b"MD0;",
        b"ST;",
        b"TX;",
        b"PS;",
        b"AI;",
        b"FA;",
        b"MD0;",
        b"ST;",
        b"TX;",
        b"KS;",
        b"PS;",
        b"AI;",
    ]
    assert delays == [0.25] * len(seen)
    assert report.aborted == runner.SILENT_ABORT_MESSAGE
    assert [row.outcome for row in report.file.commands] == [
        "data",
        "refused",
        "silent",
        "silent",
        "silent",
        "silent",
        "silent",
    ]


async def test_identity_reports_the_answer_that_matched() -> None:
    # MOR-4464 finding 4: G7250 answers 19 00 with the echoed address
    # and 1d 19 with the model id; the file must report the matching
    # answer (parsed 7250), not the first one (parsed a0).
    config = _load("g7250")
    addr = config.civ_addr
    addr_echo = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x19, sub=0x00, data=bytes((addr,))
    )
    model = build_civ_frame(CONTROLLER_ADDR, addr, 0x1D, data=bytes.fromhex("197250"))
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_nak_except(
            seen,
            {
                bytes.fromhex("1900"): [addr_echo],
                bytes.fromhex("1d19"): [model],
            },
            addr=addr,
        ),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=_subset(config, "get_freq"),
    )
    assert report.aborted is None
    assert report.file.radio.identity_matches_profile is True
    assert report.file.radio.identity_reported.parsed == "7250"
    assert report.file.radio.identity_reported.raw == model.hex()


async def test_identity_falls_back_to_the_first_answer() -> None:
    # MOR-4464 finding 4: when no answer matches, or all stay silent,
    # the report keeps the first answer deterministically.
    config = _load("g7250")
    addr = config.civ_addr
    wrong_model = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x1D, data=bytes.fromhex("199999")
    )
    addr_echo = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x19, sub=0x00, data=bytes((addr,))
    )
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_nak_except(
            seen,
            {
                bytes.fromhex("1900"): [addr_echo],
                bytes.fromhex("1d19"): [wrong_model],
            },
            addr=addr,
        ),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=_subset(config, "get_freq"),
    )
    assert report.file.radio.identity_matches_profile is False
    assert report.file.radio.identity_reported.raw == addr_echo.hex()
    assert report.file.radio.identity_reported.parsed == format(addr, "02x")


async def test_identity_mismatch_does_not_stop_the_run() -> None:
    config = _load("ic7300")
    fake = CivSerialFake(model="IC-7300", model_id=b"\x99", echo=False)
    reader, writer = await open_serial_port(
        "ic7300", baudrate=CIV_BAUD, opener=fake.opener
    )
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=await _civ_exchange(reader, writer, config.civ_addr),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
        items=_subset(config, "get_freq"),
    )
    assert report.file.radio.identity_matches_profile is False
    assert report.file.commands[0].outcome == "data"
    assert report.aborted is None


def _canned_stub(config: RigConfig, seen: list[bytes]) -> runner.Exchange:
    # From the radio to us: a declared-only probe takes no other direction.
    nak = build_civ_frame(CONTROLLER_ADDR, config.civ_addr, 0xFA)

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        if config.protocol_type == "yaesu_cat":
            return b"ID0840;" if request == b"ID;" else b"?;"
        return nak

    return exchange


def _probe_toml_paths() -> list[Path]:
    return [
        path
        for path in sorted(RIGS_DIR.glob("*.toml"))
        if not path.name.startswith("_") and not path.name.endswith(".draft.toml")
    ]


def _sibling_configs() -> list[RigConfig]:
    return [load_rig(path) for path in _probe_toml_paths()]


async def test_run_records_expected_and_skipped() -> None:
    """The file marks borrowed reads absent and lists what was not sent."""
    from rigplane.probe.readlist import build_read_plan

    config = _load("g7250")
    siblings = _sibling_configs()
    plan = build_read_plan(config, siblings=siblings)
    seen: list[bytes] = []
    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=_canned_stub(config, seen),
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
        siblings=siblings,
    )
    assert report.file.skipped == plan.skipped
    by_name = {row.name: row for row in report.file.commands}
    assert by_name["get_auto_notch"].expected == "absent"
    assert "bytes from profile(s)" in by_name["get_auto_notch"].note
    assert by_name["get_freq"].expected == "present"
    assert "get_memory_contents" not in by_name
    assert {entry.reason for entry in report.file.skipped} >= {
        "private",
        "response_code",
        "unsafe_family",
        "no_unambiguous_bytes",
    }


async def test_runner_sends_only_what_readlist_produced() -> None:
    """No-TX-ever over the runner: every sent body is allow-listed.

    Declared-absent reads are asked too (borrowed sibling bytes), so the
    allow-list carries the borrowed bodies and the refused families stay
    refused first.
    """
    from rigplane.commands.command_spec import CatCommandSpec
    from rigplane.probe.readlist import (
        compile_cat_template,
        identity_requests,
        is_forbidden,
    )

    siblings = _sibling_configs()
    for toml_path in _probe_toml_paths():
        config = load_rig(toml_path)
        if config.protocol_type not in ("civ", "yaesu_cat"):
            continue
        if config.probe_declared_only:
            # A declared-only probe refuses private reads and sibling
            # loans, so the same allow-list check runs on its own plan.
            plan = build_read_plan(config)
            private: bool = False
            lenders: list[RigConfig] | None = None
        else:
            plan = build_read_plan(config, include_private=True, siblings=siblings)
            private = True
            lenders = siblings
        items = list(plan.asked)
        produced = {item.body for item in items}
        identity = {item.body for item in identity_requests(config)}
        seen: list[bytes] = []
        report = await runner.run_probe(
            config,
            config_toml_sha256="0" * 64,
            exchange=_canned_stub(config, seen),
            port_kind="usb",
            baud=YAESU_BAUD,
            label="",
            include_private=private,
            gap_s=GAP,
            timeout_s=TIMEOUT,
            siblings=lenders,
        )
        assert report.file.skipped == plan.skipped
        assert seen, toml_path.name
        assert set(seen) <= produced | identity, toml_path.name
        assert report.aborted is None, toml_path.name
        if config.protocol_type == "yaesu_cat":
            reads = [
                spec.read
                for spec in config.commands.values()
                if isinstance(spec, CatCommandSpec) and spec.read
            ]
            writes = [
                spec.write
                for spec in config.commands.values()
                if isinstance(spec, CatCommandSpec) and spec.write
            ]
            read_matchers = [compile_cat_template(t) for t in reads]
            write_matchers = [compile_cat_template(t) for t in writes]
            for body in seen:
                line = body.decode("ascii")
                assert any(p.fullmatch(line) for p in read_matchers), line
                assert not any(p.fullmatch(line) for p in write_matchers), line
        else:
            allowed = build_allowed_bodies(
                config.to_profile(),
                include_private=private,
                borrowed_bodies=[item.body for item in items],
            )
            for body in seen:
                assert not is_forbidden(body, allowed), body.hex()


# --- P2 batch ---


async def test_unknown_request_answer_is_data_not_unsolicited() -> None:
    # P2: unknown:7f answered by a valid frequency frame is data; the
    # unknown-request policy applies during attribution, not just in
    # the classifier.
    from rigplane.probe.readlist import build_read_plan

    config = _load("ic7300")
    addr = config.civ_addr
    (item,) = [
        entry for entry in build_read_plan(config).asked if entry.name == "unknown:7f"
    ]
    answer = build_civ_frame(
        CONTROLLER_ADDR, addr, 0x03, data=bytes.fromhex("0000601234")
    )
    nak = _nak_frame(addr)

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request == item.body:
            return answer
        return nak

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=[item],
    )
    assert [row.outcome for row in report.file.commands] == ["data"]
    assert report.file.commands[0].name == "unknown:7f"
    assert report.file.commands[0].reply_hex == answer.hex()
    assert report.file.unsolicited == ()


async def test_unsolicited_timestamps_are_captured_at_arrival() -> None:
    # P2: pushes are timestamped when observed, not when the answer wait
    # ends. The fake clock advances on every exchange call; the two
    # strays must land 200 ms apart, not share one end-of-wait time.
    from unittest.mock import patch

    config = _load("ftx1")
    (item,) = [
        entry for entry in build_read_plan(config).asked if entry.name == "get_freq"
    ]
    now = [1000.0]
    pending: list[bytes | None] = []
    freq_calls = 0

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        nonlocal freq_calls
        now[0] += 0.2
        if request is not None:
            if request == b"ID;":
                return b"ID0840;"
            if request == b"FA;":
                freq_calls += 1
                if freq_calls == 2:
                    pending.extend([b"ID0840;", b"ID0841;", b"FA07074000;"])
                    return pending.pop(0)
                return b"FA07074000;"
            return b"?;"
        if pending:
            return pending.pop(0)
        return None

    with patch("time.monotonic", side_effect=lambda: now[0]):
        report = await runner.run_probe(
            config,
            config_toml_sha256="0" * 64,
            exchange=exchange,
            port_kind="usb",
            baud=YAESU_BAUD,
            label="",
            include_private=False,
            gap_s=GAP,
            # Longer than the scripted clock advances: the answer wait
            # must survive all three exchange calls.
            timeout_s=TIMEOUT,
            items=[item],
        )
    stray_rows = [
        row
        for row in report.file.unsolicited
        if row.hex in (b"ID0840;".hex(), b"ID0841;".hex())
    ]
    assert [row.hex for row in stray_rows] == [b"ID0840;".hex(), b"ID0841;".hex()]
    assert stray_rows[1].t_ms - stray_rows[0].t_ms == pytest.approx(200.0)


async def test_identity_transport_failure_sends_nothing_after() -> None:
    # P2: when identity reading breaks the transport, the before
    # snapshot and the main pass send nothing more.
    config = _load("ftx1")
    seen: list[bytes] = []

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        assert request is not None
        seen.append(request)
        raise OSError("device is gone")

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
    )
    assert seen == [b"ID;"]
    assert report.file.termination.status == "transport_error"
    assert "identity" in report.file.termination.detail


async def test_after_snapshot_transport_failure_names_the_phase() -> None:
    # P2: a break in the final snapshot stops the run with the
    # transport_error termination; nothing is sent afterwards.
    from rigplane.probe.readlist import snapshot_names

    config = _load("ftx1")
    plan = build_read_plan(config)
    assert b"FA;" in {
        item.body
        for item in plan.asked
        if item.name in snapshot_names(config, {i.name for i in plan.asked})
    }
    seen: list[bytes] = []
    freq_calls = 0

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        nonlocal freq_calls
        assert request is not None
        seen.append(request)
        if request == b"FA;":
            freq_calls += 1
            if freq_calls == 3:
                raise OSError("device is gone")
            return b"FA07074000;"
        if request == b"ID;":
            return b"ID0840;"
        return b"?;"

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
    )
    assert freq_calls == 3
    assert report.file.termination.status == "transport_error"
    assert "snapshot" in report.file.termination.detail
    assert seen.count(b"FA;") == 3
    # What the broken link kept back was not compared: no false change.
    assert report.file.snapshot.before["get_freq"] is not None
    assert report.file.snapshot.after["get_freq"] is None
    assert report.file.snapshot.changed == []


async def test_eof_partial_bytes_land_in_unsolicited() -> None:
    # P2: bytes received before the disconnect are retained in the
    # file, and the row reads transport_error rather than silence.
    config = _load("ic7300")
    addr = config.civ_addr
    (item,) = [
        entry for entry in build_read_plan(config).asked if entry.name == "unknown:7f"
    ]
    partial = bytes.fromhex("fefefe94e00301")
    nak = _nak_frame(addr)

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request == item.body:
            raise asyncio.IncompleteReadError(partial, 64)
        return nak

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=CIV_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=SHORT_TIMEOUT,
        items=[item],
    )
    assert [row.outcome for row in report.file.commands] == ["transport_error"]
    assert partial.hex() in [row.hex for row in report.file.unsolicited]


async def test_send_gate_refuses_a_body_off_the_allow_list() -> None:
    # Class sweep: the allow-list check lives at the one send gate, not
    # only where the read list is built. A forbidden body raises before
    # anything is transmitted.
    gate = runner._SendGate(GAP, allowed=frozenset({b"FA;"}))

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        raise AssertionError("forbidden bodies are never sent")

    with pytest.raises(ValueError, match="not in the read list"):
        await runner._gated_ask(
            gate,
            exchange,
            b"ROGUE;",
            SHORT_TIMEOUT,
            attribute=lambda chunk: True,
            garbled=lambda chunk: False,
        )


async def test_answer_after_many_strays_is_found() -> None:
    # MOR-7013 A: a scope left on sends a burst of pushes (11 frames
    # per waveform) before the answer; only the reply deadline ends
    # the wait, so the answer still settles the row. The report keeps
    # only the first few pushes. The fake clock advances on every
    # exchange call, the way the timestamp test next door drives time.
    from unittest.mock import patch

    config = _load("ftx1")
    now = [1000.0]
    pending: list[bytes | None] = []
    freq_calls = 0

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        nonlocal freq_calls
        now[0] += 0.01
        if request is not None:
            if request == b"ID;":
                return b"ID0840;"
            if request == b"FA;":
                freq_calls += 1
                if freq_calls == 2:
                    pending.extend([b"TX0;"] * 30 + [b"FA14074000;"])
                    return pending.pop(0)
                return b"FA14074000;"
            return b"?;"
        if pending:
            return pending.pop(0)
        return None

    with patch("time.monotonic", side_effect=lambda: now[0]):
        report = await runner.run_probe(
            config,
            config_toml_sha256="0" * 64,
            exchange=exchange,
            port_kind="usb",
            baud=YAESU_BAUD,
            label="",
            include_private=False,
            gap_s=GAP,
            timeout_s=TIMEOUT,
            items=_subset(config, "get_freq"),
        )
    assert [row.outcome for row in report.file.commands] == ["data"]
    assert report.file.commands[0].reply_hex == b"FA14074000;".hex()
    assert report.aborted is None
    assert [row.hex for row in report.file.unsolicited] == [b"TX0;".hex()] * 8


async def test_endless_strays_end_at_the_deadline() -> None:
    # MOR-7013 A: pushes that never stop end the wait at the reply
    # deadline, not at a count; the row is unsolicited and the run goes
    # on. The fake clock moves 1/64 s (an exact float) per exchange call,
    # so a window of 1/4 s takes the request and 15 more reads.
    from unittest.mock import patch

    config = _load("ftx1")
    now = [1000.0]
    freq_calls = 0
    more_reads = 0

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        nonlocal freq_calls, more_reads
        now[0] += 1 / 64
        if request == b"ID;":
            return b"ID0840;"
        if request == b"FA;":
            freq_calls += 1
            if freq_calls == 2:
                return b"TX0;"
            return b"FA14074000;"
        if request is None:
            more_reads += 1
            return b"TX0;"
        return b"?;"

    with patch("time.monotonic", side_effect=lambda: now[0]):
        report = await runner.run_probe(
            config,
            config_toml_sha256="0" * 64,
            exchange=exchange,
            port_kind="usb",
            baud=YAESU_BAUD,
            label="",
            include_private=False,
            gap_s=GAP,
            timeout_s=1 / 4,
            items=_subset(config, "get_freq"),
        )
    assert [row.outcome for row in report.file.commands] == ["unsolicited"]
    assert report.file.commands[0].reply_hex is None
    assert report.aborted is None
    assert [row.hex for row in report.file.unsolicited] == [b"TX0;".hex()] * 8
    assert more_reads == 15


async def test_broken_link_leaves_after_snapshot_unobserved() -> None:
    # MOR-7013 B: when the run stops before the second snapshot, every
    # name stays not observed instead of repeating the first snapshot,
    # and nothing counts as changed.
    from rigplane.probe.model import ProbeFile

    config = _load("ftx1")

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        if request == b"ID;":
            return b"ID0840;"
        if request == b"FA;":
            return b"FA14074000;"
        if request == b"KS;":
            raise OSError("device is gone")
        if request is None:
            return None
        return b"?;"

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
        items=_subset(config, "get_freq", "get_keyer_speed"),
    )
    assert "Transport error" in (report.aborted or "")
    before = report.file.snapshot.before
    after = report.file.snapshot.after
    assert set(after) == set(before)
    assert any(value is not None for value in before.values())
    assert all(value is None for value in after.values())
    assert report.file.snapshot.changed == []
    file = ProbeFile.from_json(report.file.to_json())
    assert all(value is None for value in file.snapshot.after.values())
    assert file.snapshot.changed == []


async def test_value_missing_from_the_first_snapshot_is_not_a_change() -> None:
    # MOR-7013 B: a value the radio gave only the second time was not
    # compared with anything, so it is kept but not listed as changed.
    config = _load("ftx1")
    freq_calls = 0

    async def exchange(request: bytes | None, timeout: float) -> bytes | None:
        nonlocal freq_calls
        if request == b"ID;":
            return b"ID0840;"
        if request == b"FA;":
            freq_calls += 1
            if freq_calls == 1:
                return None
            return b"FA14074000;"
        if request is None:
            return None
        return b"?;"

    report = await runner.run_probe(
        config,
        config_toml_sha256="0" * 64,
        exchange=exchange,
        port_kind="usb",
        baud=YAESU_BAUD,
        label="",
        include_private=False,
        gap_s=GAP,
        timeout_s=TIMEOUT,
        items=_subset(config, "get_freq"),
    )
    assert report.aborted is None
    assert report.file.snapshot.before["get_freq"] is None
    assert report.file.snapshot.after["get_freq"] == "FA14074000;"
    assert report.file.snapshot.changed == []
