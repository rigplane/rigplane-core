"""IC-7300 capture bridge guard: only profile GETs and scope switches pass."""

from __future__ import annotations

import importlib.util
import sys
from collections import Counter
from pathlib import Path

import pytest

# The production CI-V exchange under test: the same implementation the
# CLI wires to the port, not a private copy.
from rigplane.cli._probe import _civ_exchange
from rigplane.core.serial_open import open_serial_port
from rigplane.probe import runner

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    path = REPO_ROOT / "scripts" / "ic7300_capture" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"ic7300_capture_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bridge = _load("bridge")
guard = bridge.make_guard("IC-7300", 0x94).allows


def frame(body_hex: str) -> bytes:
    return bytes.fromhex("fefe94e0" + body_hex + "fd")


def test_reads_the_profile_declares_pass() -> None:
    for read in ("03", "04", "1900", "1502", "1513", "2712"):
        assert guard(frame(read)), read


def test_borrowed_sibling_reads_pass_the_guard() -> None:
    # MOR-4464 finding 1: IC-7300 borrows get_scope_rbw (27 1f) from the
    # IC-7610, so the guard built from the complete read plan admits it.
    assert guard(frame("271f"))


def test_status_reads_pass_but_their_write_forms_do_not() -> None:
    for read in ("1c00", "1c01", "271400", "271500", "271a00", "271e0101"):
        assert guard(frame(read)), read
    for write in ("1c0001", "1c0100", "1c0101", "1c0102", "27140001", "271e010100"):
        assert not guard(frame(write)), write


def test_scope_switches_pass_and_other_scope_writes_do_not() -> None:
    assert guard(frame("271001")) and guard(frame("271100"))
    assert not guard(frame("271502"))  # scope span write-shaped
    assert not guard(frame("271002"))  # value outside the on/off pair


def test_every_write_family_is_refused() -> None:
    for write in (
        "050000071400",  # set frequency
        "0601",  # set mode
        "1c0001",  # PTT on
        "1c0101",  # tuner
        "180001",  # power on
        "07",  # VFO select
        "14010128",  # set AF level
        "0e01",  # scan
        "1a05000100",  # menu write-shaped
        "171234",  # CW send
    ):
        assert not guard(frame(write)), write


def test_wrong_addresses_and_junk_are_refused() -> None:
    assert not guard(bytes.fromhex("fefe00e003fd"))  # broadcast
    assert not guard(bytes.fromhex("fefe94e103fd"))  # not from the controller
    assert not guard(b"\xfe\xfe\xfd")


@pytest.mark.timeout(10)
@pytest.mark.usefixtures("virtual_clock")
async def test_probe_driver_through_the_guarded_bridge_is_never_blocked(
    tmp_path,
) -> None:
    """The probe and the bridge guard pass each other untouched.

    Rehearsal of the bench path on a fake: ``rigplane probe`` connects
    to the guarded recorder over ``socket://`` and every read the
    profile lists reaches the radio; a blocked frame here would mean
    the bench session silently loses requests.

    The virtual clock keeps the probe's answer window open (MOR-5212).
    Socket readiness still delivers replies to the probe. The test watchdog
    bounds the wait if a reply never arrives.
    """
    from rigplane.profiles.rig_loader import discover_rigs
    from rigplane_testkit.serial import CivSerialFake, SerialCivRecorder, civ_frames

    rigs = discover_rigs(REPO_ROOT / "rigs")
    config = rigs["IC-7300"]
    fake = CivSerialFake(echo=False)
    out = tmp_path / "rec.jsonl"
    rec = SerialCivRecorder(
        "fake-tty",
        out,
        opener=fake.opener,
        client_filter=bridge.make_guard("IC-7300", 0x94).new_filter,
    )
    await rec.start()
    try:
        reader, writer = await open_serial_port(
            f"socket://127.0.0.1:{rec.listen_port}", baudrate=115200
        )
        try:
            inner = await _civ_exchange(reader, writer, 0x94)
            sent = 0

            async def exchange(request: bytes | None, timeout: float):
                nonlocal sent
                if request:
                    sent += 1
                return await inner(request, timeout)

            report = await runner.run_probe(
                config,
                "0" * 64,
                exchange=exchange,
                port_kind="usb",
                baud=115200,
                label="",
                include_private=False,
                gap_s=0.0,
                timeout_s=0.5,
                siblings=list(rigs.values()),
            )
        finally:
            writer.close()
    finally:
        await rec.stop()
    assert rec.blocked_lines == 0
    assert report.aborted is None
    assert {row.outcome for row in report.file.commands} <= {
        "data",
        "refused",
        "ack_only",
    }
    capture = list(civ_frames(out))
    counts = Counter(direction for _, direction, _ in capture)
    assert counts == {"c2r": sent, "r2c": sent}
    through = {
        frame[4:-1].hex() for _, direction, frame in capture if direction == "c2r"
    }
    # Every read of the pass reached the fake, the borrowed scope RBW read
    # included, instead of being blocked.
    assert {row.request_hex for row in report.file.commands} <= through
    assert "271f" in through
