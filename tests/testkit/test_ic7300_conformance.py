"""IC-7300 conformance: the serial fake against the recorded bench radio.

``tests/fixtures/ic7300/`` holds what the real bench IC-7300 answered over
its USB CI-V port (2026-10-21, 19200 baud, read-only; README there has the
provenance). These tests pin the recorded wire facts and measure
``CivSerialFake`` built from its simulation profile
(``tests/testkit/ic7300_fakes.py: ic7300_profile_fake``, the fake
``serve --radio ic7300`` serves) against them, classifying each request's
reply from the wire (nak / ack / data with receiver, command, sub and payload
length), never comparing live state values.

Known divergences live in ``conformance_ledger.json`` next to the fixtures,
keyed ``usb:<request hex>``; the ratchet is the IC-7610 one
(``test_ic7610_conformance._assert_ledger_exact``): an observed divergence
missing from the ledger fails, and so does a ledger entry no longer observed.

The structural checks run on the shared virtual clock
(``rigplane.testing.timing``): the fake schedules replies and scope ticks
as loop timers, so the tests advance the clock in slices and read the
replies off the real socket; ``await_until`` keeps a real deadline for a
reply that never comes.
"""

from __future__ import annotations

import asyncio
import json
import statistics
from pathlib import Path

import pytest

from rigplane.commands import parse_civ_frame
from rigplane.profiles import resolve_radio_profile
from rigplane.profiles.rig_loader import discover_rigs
from rigplane.testing.timing import VirtualClock, await_until

from testkit.ic7300_fakes import (
    FIXTURES,
    ic7300_answer_table,
    ic7300_profile_fake,
    ic7300_usb_fake,
)
from testkit.test_ic7610_conformance import (
    _assert_ledger_exact,
    _ask_serial_fake,
    _describe,
    _recorded_class,
)

pytestmark = pytest.mark.timeout(30)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RADIO_ADDR = 0x94
# probe: allow-list GETs; server_poll: Core server polling (19200);
# scope_session: Core server with the scope on (115200).
WINDOWS = ("probe", "server_poll", "scope_session")
WAVE_PREFIX = b"\xfe\xfe\xe0\x94\x27\x00"

# Probes the real IC-7300 NAKed (probe_answers.json), by cause:
#   * bare scope reads: Core sends these with a selector byte, so the NAK is a
#     probe artefact, not a profile defect (27 00 is the wave stream itself);
#   * cmd29: the IC-7300 has no Command29 wrapper (single receiver);
#   * unknown: the deliberately unknown requests, NAKed as designed;
#   * get_bsr / get_tx_band_edge: declared by rigs/ic7300.toml, refused by the
#     radio in the bare form probed (needs its own capture to resolve).
_RECORDED_NAKS = frozenset(
    {
        "get_scope_edge", "get_scope_fixed_edge", "get_scope_hold", "get_scope_mode",
        "get_scope_ref", "get_scope_span", "get_scope_speed", "get_scope_vbw",
        "get_scope_wave",
        "cmd29:get_freq:0", "cmd29:get_freq:1",
        "unknown:1a050999", "unknown:7f", "unknown:147e", "unknown:277f",
        "get_bsr", "get_tx_band_edge",
    }
)  # fmt: skip


def _expected_probe_bodies() -> set[bytes]:
    from rigplane.probe.readlist import build_read_plan

    rigs = discover_rigs(REPO_ROOT / "rigs")
    config = rigs["IC-7300"]
    # The fixture records what the bench radio was asked before borrowing
    # existed, so the expected set stays the native-only plan: no siblings.
    plan = build_read_plan(config)
    native = {item.body for item in plan.asked}
    # The retired scripts/ic7610_capture probe also sent cmd29 get_freq for
    # both receivers on this single-receiver radio; the recording keeps
    # those two requests, the promoted probe no longer asks them.
    retired_cmd29_freq = {bytes((0x29, receiver, 0x03)) for receiver in (0x00, 0x01)}
    return native | retired_cmd29_freq


def _rows() -> list[dict]:
    return [
        json.loads(line)
        for line in (FIXTURES / "civ_pairs.jsonl").read_text().splitlines()
        if line
    ]


def _ledger() -> dict:
    return json.loads((FIXTURES / "conformance_ledger.json").read_text())


def _pairs(windows: tuple[str, ...] = WINDOWS) -> list[tuple[bytes, bytes | None]]:
    """First-occurrence (request, closing reply) pairs, file order, no echo."""
    rows = [r for r in _rows() if r["window"] in windows]
    pairs: list[tuple[bytes, bytes | None]] = []
    seen: set[bytes] = set()
    i = 0
    while i < len(rows):
        if rows[i]["dir"] != "c2r":
            i += 1
            continue
        request = bytes.fromhex(rows[i]["frame"])
        i += 1
        reply = None
        if i < len(rows) and rows[i]["dir"] == "r2c":
            reply = bytes.fromhex(rows[i]["frame"])
            i += 1
        if request not in seen:
            seen.add(request)
            pairs.append((request, reply))
    return pairs


_NAMED_IDS = frozenset({"latency", "baud_gate", "scope_wave"})


def _is_usb_key(key: str) -> bool:
    return key.startswith("usb:")


def _is_named_key(key: str) -> bool:
    return key in _NAMED_IDS


def _evidence() -> dict:
    return json.loads((FIXTURES / "evidence.json").read_text())


# ---------------------------------------------------------------------------
# Recorded facts
# ---------------------------------------------------------------------------


def test_fixture_framing_addressing_and_no_echo() -> None:
    rows = _rows()
    assert {row["window"] for row in rows} == {*WINDOWS, "scope_session_scope"}
    for row in rows:
        assert set(row) == {"window", "transport", "t", "dir", "frame"}
        assert row["transport"] == "usb"
        frame = bytes.fromhex(row["frame"])
        assert frame[:2] == b"\xfe\xfe" and frame[-1] == 0xFD
        to_addr, from_addr = (0x94, 0xE0) if row["dir"] == "c2r" else (0xE0, 0x94)
        assert (frame[2], frame[3]) == (to_addr, from_addr)
    requests = {row["frame"] for row in rows if row["dir"] == "c2r"}
    # The recorded USB CI-V port does not echo: no radio frame equals a request.
    assert all(row["frame"] not in requests for row in rows if row["dir"] == "r2c")
    table = ic7300_answer_table()
    assert table.echo is False
    assert ic7300_usb_fake().echo is False


def test_recorded_request_set_is_the_profile_probe_list() -> None:
    expected = _expected_probe_bodies()
    recorded = {request[4:-1] for request, _ in _pairs(("probe",))}
    assert recorded == expected, (
        "fixture drifted from rigs/ic7300.toml: "
        f"only recorded {sorted(h.hex() for h in recorded - expected)}, "
        f"only in profile {sorted(h.hex() for h in expected - recorded)}"
    )


def test_pairs_agree_with_probe_answers_and_naks_are_pinned() -> None:
    answers = json.loads((FIXTURES / "probe_answers.json").read_text())
    by_frame = {a["frame_hex"]: a for a in answers["probes"]}
    for request, reply in _pairs(("probe",)):
        entry = by_frame[request.hex()]
        assert reply is not None
        assert (entry["class"] == "nak") == (parse_civ_frame(reply).command == 0xFA), (
            request.hex()
        )
    naked = {a["name"] for a in answers["probes"] if a["class"] == "nak"}
    assert naked == _RECORDED_NAKS
    assert answers["summary"] == {
        "data": 151, "ack": 0, "nak": 17, "silence": 0, "error": 0,
    }  # fmt: skip


async def test_identity_answer_is_the_profile_id() -> None:
    profile = resolve_radio_profile(model="IC-7300")
    reply = dict(_pairs())[bytes.fromhex("fefe94e01900fd")]
    assert reply is not None
    assert parse_civ_frame(reply).data == bytes.fromhex(
        profile.expected_identity_ids[0]
    )
    fake = ic7300_usb_fake()
    reader, writer = await fake.opener(url="socket://conformance", baudrate=19200)
    try:
        writer.write(bytes.fromhex("fefe94e01900fd"))
        await writer.drain()
        sim_class, _ = await _ask_serial_fake(reader, b"")
    finally:
        writer.close()
    assert sim_class == _recorded_class(reply)


# ---------------------------------------------------------------------------
# Replay and ratchet
# ---------------------------------------------------------------------------


class _WithoutWave:
    """A reader that drops the scope's ``27 00`` packets, as a client's filter does."""

    def __init__(self, reader) -> None:
        self._reader = reader

    async def readuntil(self, separator: bytes) -> bytes:
        while True:
            frame = bytes(await self._reader.readuntil(separator))
            if not frame.startswith(WAVE_PREFIX):
                return frame


async def _collect_usb_divergences(table_rows=None) -> dict[str, tuple[str, str]]:
    # The recorded windows span two radio settings (19200 locked, then 115200),
    # so the replay opens a link that reports no baud: baud behaviour is the
    # structural check below. No reply latency, to keep the replay quick.
    fake = ic7300_profile_fake(reply_latency_s=0.0)
    raw_reader, writer = await fake.opener(url="socket://conformance")
    reader = _WithoutWave(raw_reader)
    observed: dict[str, tuple[str, str]] = {}
    try:
        for request, reply in _pairs():
            writer.write(request)
            await writer.drain()
            sim_class, _ = await _ask_serial_fake(reader, request)
            recorded_class = _recorded_class(reply)
            if sim_class != recorded_class:
                observed["usb:" + request.hex()] = (
                    _describe(recorded_class),
                    _describe(sim_class),
                )
    finally:
        writer.close()
    return observed


async def test_usb_replay_divergences_match_ledger() -> None:
    _assert_ledger_exact(
        await _collect_usb_divergences(), _is_usb_key, ledger=_ledger()
    )


#: Virtual budget for one fake round trip. The IC-7300 profile answers reads
#: after ``reply_latency_ms`` (30 ms); the bound also covers the serial
#: helper's own 0.3 s silence bound, in small slices so a latency
#: measurement still measures the fake's modelled delay.
_SERIAL_ROUND_TRIP_BUDGET_S = 1.0
_CLOCK_SLICE_S = 0.005
#: How long (virtual) to wait for scope wave frames after wave output on.
_SCOPE_READ_BUDGET_S = 1.0


async def _ask_serial_fake_soon(
    clock: VirtualClock, reader: asyncio.StreamReader, request: bytes
) -> tuple[tuple, bool, float]:
    """Read the fake's answer to one written request on a virtual loop.

    ``CivSerialFake`` schedules replies with ``loop.call_at``: on a frozen
    virtual loop the reply timer (and the helper's own silence bound) never
    fires unless the clock moves. Each slice delivers newly due replies
    through the real socket, so a caller measuring virtual time still
    measures the fake's modelled delay. ``elapse`` fires each due timer at
    its own due time, so the timestamp taken inside the reply task lands on
    the reply itself rather than on the end of the slice that delivered it.
    The trailing ``await_until`` keeps a REAL deadline, so a reply that
    never comes fails fast instead of stalling to the pytest watchdog.

    Returns the ``_ask_serial_fake`` pair plus the virtual time at which
    the reply task observed its answer.
    """
    completed_at: list[float] = []

    async def _timed() -> tuple[tuple, bool]:
        result = await _ask_serial_fake(reader, request)
        completed_at.append(clock())
        return result

    task = asyncio.create_task(_timed())
    try:
        elapsed = 0.0
        while not task.done() and elapsed < _SERIAL_ROUND_TRIP_BUDGET_S:
            step = min(_CLOCK_SLICE_S, _SERIAL_ROUND_TRIP_BUDGET_S - elapsed)
            await clock.elapse(step)
            elapsed += step
        await await_until(task.done, description="the fake's reply to a request")
        return (*task.result(), completed_at[0])
    except BaseException:
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        raise


async def _collect_structural_divergences(
    clock: VirtualClock,
) -> dict[str, tuple[str, str]]:
    observed: dict[str, tuple[str, str]] = {}
    answers = json.loads((FIXTURES / "probe_answers.json").read_text())
    lat = sorted(a["latency_ms"] for a in answers["probes"] if a["class"] == "data")
    recorded_latency = (
        f"median {statistics.median(lat)} ms (min {lat[0]}, max {lat[-1]})"
    )

    fake = ic7300_profile_fake(baud=115200)
    reader, writer = await fake.opener(url="socket://conformance", baudrate=115200)
    try:
        timings = []
        for request, _ in _pairs(("probe",))[:25]:
            started = clock()
            writer.write(request)
            await writer.drain()
            _, _, done_at = await _ask_serial_fake_soon(clock, reader, request)
            timings.append((done_at - started) * 1000)
        sim_median = statistics.median(timings)
        if sim_median < 0.5 * lat[0]:
            observed["latency"] = (
                recorded_latency,
                "answers instantly (no reply delay)",
            )
    finally:
        writer.close()

    stream = _evidence()["scope_stream_115200"]
    rows = [r for r in _rows() if r["window"] == "scope_session_scope"]
    assert rows and all(r["dir"] == "r2c" for r in rows)  # recorded whole sweeps
    fake = ic7300_profile_fake(baud=115200)
    reader, writer = await fake.opener(url="socket://conformance", baudrate=115200)
    try:
        for switch in ("fefe94e0271001fd", "fefe94e0271101fd"):
            writer.write(bytes.fromhex(switch))
        await writer.drain()
        # The switch ACKs come first, the wave after them: advance the
        # virtual loop in slices (the scope ticks are loop timers) and
        # collect what the real socket delivers, up to a virtual second.
        got = b""
        deadline = clock() + _SCOPE_READ_BUDGET_S
        while clock() < deadline and WAVE_PREFIX not in got:
            step = min(_CLOCK_SLICE_S, deadline - clock())
            read_task = asyncio.create_task(reader.read(8192))
            await clock.elapse(step)
            if read_task.done():
                chunk = read_task.result()
                if not chunk:
                    break  # the link closed: no more frames can arrive
                got += chunk
            else:
                read_task.cancel()
                try:
                    await read_task
                except asyncio.CancelledError:
                    pass
    finally:
        writer.close()
    if WAVE_PREFIX not in got:
        observed["scope_wave"] = (
            f"{stream['sweeps_per_s']} sweeps/s of {stream['seq_max']} packets "
            f"(median gap {stream['sweep_gap_ms']['median']} ms) after wave output on, "
            "at 115200",
            "no wave frames after wave-on",
        )

    baud = _evidence()["baud"]
    silent_baud = baud["silent_at"][0]
    reader2, writer2 = await ic7300_profile_fake().opener(
        url="socket://conformance", baudrate=silent_baud
    )
    try:
        identity = bytes.fromhex("fefe94e01900fd")
        writer2.write(identity)
        await writer2.drain()
        answered, _, _ = await _ask_serial_fake_soon(clock, reader2, identity)
    finally:
        writer2.close()
    if answered != ("silence",):  # the recorded radio stays silent at that baud
        observed["baud_gate"] = (
            f"answers only at {baud['answers_at'][0]} baud, silent at "
            + ", ".join(str(b) for b in baud["silent_at"]),
            "answers at any baud",
        )
    return observed


async def test_structural_divergences_match_ledger(
    virtual_clock: VirtualClock,
) -> None:
    _assert_ledger_exact(
        await _collect_structural_divergences(virtual_clock),
        _is_named_key,
        ledger=_ledger(),
    )


def test_every_ledger_key_has_exactly_one_owner_and_a_ticket() -> None:
    for key, value in _ledger().items():
        assert _is_usb_key(key) != _is_named_key(key), key
        assert set(value) == {"recorded", "simulator", "ticket"}


async def test_ratchet_fails_on_a_divergence_missing_from_the_ledger() -> None:
    observed = {"latency": ("median 30.9 ms", "answers instantly (no reply delay)")}
    with pytest.raises(AssertionError, match="missing from the ledger"):
        _assert_ledger_exact(observed, _is_named_key, ledger={})


async def test_ratchet_fails_on_a_stale_named_entry(
    virtual_clock: VirtualClock,
) -> None:
    ledger = {
        "latency": {
            "recorded": "median 30.9 ms", "simulator": "instant", "ticket": "MOR-3597",
        }
    }  # fmt: skip
    with pytest.raises(AssertionError, match="stale"):
        _assert_ledger_exact(
            await _collect_structural_divergences(virtual_clock),
            _is_named_key,
            ledger=ledger,
        )


async def test_ratchet_fails_on_a_bogus_ledger_entry() -> None:
    ledger = _ledger()
    ledger["usb:fefe94e07ffd"] = {
        "recorded": "nak", "simulator": "silence", "ticket": "MOR-3597",
    }  # fmt: skip
    with pytest.raises(AssertionError):
        _assert_ledger_exact(
            await _collect_usb_divergences(), _is_usb_key, ledger=ledger
        )
