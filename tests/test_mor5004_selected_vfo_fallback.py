"""MOR-5004: the plain 03/04 read when the selected-VFO reads stay silent.

IC-9700 firmware older than 1.10 never answers CI-V 25 00 (frequency) or
26 00 (mode), so Core start-up stopped on those reads. A profile that
documents the gap declares ``[vfo.selected_vfo_read_fallback]``; the plain
read may then stand in, but only while its answer can only be MAIN's.

Every gate case runs the real chain: a real ``IcomRadio`` whose replies go
through ``CivRuntime._route_civ_frame``, the real initial fetch, the real
``RadioPoller`` executor and drain, and the real start-up gate, with the
gate's own clock replaced by a ``VirtualClock`` (``scope_to``). A read the
fake radio leaves silent is closed as an answer-window timeout, which is
what the drain's expiry reports.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from rigplane.commands import CONTROLLER_ADDR, parse_civ_frame
from rigplane.core.acquisition_scheduler import AcquisitionScheduler
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.types import bcd_encode
from rigplane.profiles import SelectedVfoReadFallback
from rigplane.profiles.rig_loader import RigLoadError, load_rig
from rigplane.runtime._state_queries import (
    acquisition_query_from_wire_tuple,
    acquisition_query_resolver_for_profile,
    read_identity_for_query,
)
from rigplane.runtime.radio import IcomRadio
from rigplane.runtime.radio_initial_state import fetch_initial_state
from rigplane.startup_abort import StartupAbortReason, parse_startup_abort_reason
from rigplane.testing.timing import VirtualClock
from rigplane.web import web_startup
from rigplane.web.radio_poller import CommandQueue, RadioPoller
from rigplane.web.server import WebConfig, WebServer

from test_startup_state_gate import _read_value

FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
MODE = FieldPath.active("main", "freq_mode", "mode")
MAIN_HZ = 145_500_000
SUB_HZ = 435_000_000
HINT = (
    "IC-9700 firmware older than 1.10 does not answer this read; updating the "
    "radio firmware fixes it"
)
#: Past any real ``time.monotonic()`` the scheduler stamped, so cadence
#: groups are due on the virtual clock from the first step.
_CLOCK_START = 1_000_000_000.0
_SELECTED_READS = (b"\x25\x00", b"\x25\x01", b"\x26\x00", b"\x26\x01")
_FALLBACK = SelectedVfoReadFallback(
    reads=(("get_selected_freq", "get_freq"), ("get_selected_mode", "get_mode"))
)


class _Radio:
    """The radio at the ``send_civ`` seam; replies go through the real CivRuntime.

    ``silent``: the selected-VFO reads left unanswered (old IC-9700
    firmware: all of 25/26).
    ``d2``: the 07 D2 answer (0 MAIN, 1 SUB), ``None`` = unanswered.
    ``plain``: whether 03/04 answer. ``split``: the 0F answer.
    ``selected_hz``: what the selected receiver's plain 03 reads.
    """

    def __init__(
        self,
        radio: IcomRadio,
        *,
        silent: tuple[bytes, ...] = _SELECTED_READS,
        d2: int | None = 0,
        plain: bool = True,
        split: bool = False,
        selected_hz: int = MAIN_HZ,
    ) -> None:
        self._radio = radio
        self.silent = silent
        self.d2 = d2
        self.plain = plain
        self.split = split
        self.selected_hz = selected_hz
        self.sent: list[bytes] = []

    def _reply(self, body: bytes) -> bytes | None:
        if body in _SELECTED_READS:
            if body in self.silent:
                return None
            if body[0] == 0x25:
                return body + bcd_encode(MAIN_HZ)
            return body + b"\x05\x00\x01"
        if body == b"\x03":
            return body + bcd_encode(self.selected_hz) if self.plain else None
        if body == b"\x04":
            return body + b"\x05\x01" if self.plain else None
        if body == b"\x07\xd2":
            return None if self.d2 is None else body + bytes((self.d2,))
        if body == b"\x0f":
            return body + (b"\x01" if self.split else b"\x00")
        return body + _read_value(parse_civ_frame(self._frame(CONTROLLER_ADDR, body)))

    def _frame(self, to_addr: int, body: bytes) -> bytes:
        addr = self._radio._radio_addr
        from_addr = addr if to_addr == CONTROLLER_ADDR else CONTROLLER_ADDR
        return bytes((0xFE, 0xFE, to_addr, from_addr)) + body + b"\xfd"

    async def send_civ(
        self,
        command: int,
        sub: int | None = None,
        data: bytes | None = None,
        **_kwargs: object,
    ) -> None:
        body = (
            bytes((command,)) + (b"" if sub is None else bytes((sub,))) + (data or b"")
        )
        self.sent.append(body)
        reply = self._reply(body)
        if reply is None:
            return
        await self._radio._civ_runtime._route_civ_frame(
            parse_civ_frame(self._frame(CONTROLLER_ADDR, reply)),
            generation=self._radio._civ_epoch,
        )

    def freq_reads(self, since: int = 0) -> list[bytes]:
        return [body for body in self.sent[since:] if body in (b"\x25\x00", b"\x03")]


def _radio(model: str, *, fallback: bool | None = None) -> IcomRadio:
    radio = IcomRadio("192.168.1.100", model=model)
    if fallback is True:
        radio._profile = replace(radio._profile, selected_vfo_read_fallback=_FALLBACK)
    elif fallback is False:
        radio._profile = replace(radio._profile, selected_vfo_read_fallback=None)
    radio._INITIAL_STATE_GAP_LAN = radio._INITIAL_STATE_GAP_SERIAL = 0.0
    return radio


async def _connected(
    radio: IcomRadio, **wire: object
) -> tuple[WebServer, _Radio, AcquisitionScheduler]:
    server = WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, await_initial_state=True),
    )
    scheduler = radio._acquisition_scheduler
    assert isinstance(scheduler, AcquisitionScheduler)
    radio._civ_runtime.advance_generation("connect")
    fake = _Radio(radio, **wire)  # type: ignore[arg-type]
    radio.send_civ = fake.send_civ  # type: ignore[method-assign]
    await fetch_initial_state(radio)
    return server, fake, scheduler


async def _run_gate(
    server: WebServer,
    radio: IcomRadio,
    scheduler: AcquisitionScheduler,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_steps: int = 3000,
) -> BaseException | None:
    """Run the start-up gate with the real poller drain; return its error, if any."""

    clock = VirtualClock(start=_CLOCK_START)
    clock.scope_to(monkeypatch, web_startup)
    poller = RadioPoller(radio, CommandQueue(), radio_state=radio.radio_state)
    server._radio_poller = poller
    drain = poller._state_acquisition_drain()
    gate = asyncio.ensure_future(
        web_startup._await_initial_state_acquisition(server, sweep=True)
    )
    try:
        for _ in range(max_steps):
            if gate.done():
                break
            # The cadence poll StateFreshnessService.tick emits.
            scheduler.due_requests(now=clock.now)
            await drain.run_once()
            for request in scheduler.pending_requests():
                if request.id in poller._acquisition_in_flight:
                    # The answer window closed with no reply.
                    scheduler.record_acquisition_failure(
                        request,
                        reason="acquisition_request_timeout",
                        failed_paths=request.paths,
                        now=clock.now,
                        link_healthy=False,
                    )
            await asyncio.sleep(0)
        assert gate.done(), f"gate still open after {clock.now:.1f}s virtual"
    finally:
        if not gate.done():
            gate.cancel()
    return gate.exception()


def _store_value(radio: IcomRadio, path: FieldPath) -> object:
    snapshot = radio._state_store.snapshot()
    for candidate in (path, path.receiver_alias()):
        assert candidate is not None
        try:
            return snapshot.field(candidate).value
        except KeyError:
            continue
    return None


# ---------------------------------------------------------------------------
# Profile data
# ---------------------------------------------------------------------------


def test_ic9700_declares_the_fallback_with_the_firmware_note() -> None:
    profile = IcomRadio("192.168.1.100", model="IC-9700")._profile
    spec = profile.selected_vfo_read_fallback
    assert spec is not None
    assert spec.reads == (
        ("get_selected_freq", "get_freq"),
        ("get_selected_mode", "get_mode"),
    )
    assert spec.firmware_note.rstrip(".") == HINT


@pytest.mark.parametrize("model", ["IC-705", "IC-7300", "IC-7610", "IC-905"])
def test_profiles_without_a_documented_gap_declare_no_fallback(model: str) -> None:
    assert (
        IcomRadio("192.168.1.100", model=model)._profile.selected_vfo_read_fallback
        is None
    )


# ---------------------------------------------------------------------------
# Start-up through the real chain
# ---------------------------------------------------------------------------


async def test_ic9700_old_firmware_main_selected_starts_on_03_and_04(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """25/26 silent, 07 D2 says MAIN, split off: start-up completes via 03/04."""

    radio = _radio("IC-9700")
    server, fake, scheduler = await _connected(radio)
    sent_before = len(fake.sent)

    error = await _run_gate(server, radio, scheduler, monkeypatch)

    assert error is None
    assert _store_value(radio, FREQ) == MAIN_HZ
    assert _store_value(radio, MODE) == "FM"
    assert b"\x03" in fake.sent[sent_before:]
    assert b"\x04" in fake.sent[sent_before:]
    fallback = radio._selected_read_fallback
    assert fallback.answered_by(FREQ) == "03"
    assert fallback.answered_by(MODE) == "04"


@pytest.mark.parametrize("d2", [1, None], ids=["sub-selected", "selection-unknown"])
async def test_ic9700_without_main_selected_never_binds_and_aborts_with_the_hint(
    monkeypatch: pytest.MonkeyPatch, d2: int | None
) -> None:
    """SUB selected or 07 D2 unanswered: no plain read, abort with the hint."""

    radio = _radio("IC-9700")
    server, fake, scheduler = await _connected(radio, d2=d2, selected_hz=SUB_HZ)
    sent_before = len(fake.sent)

    error = await _run_gate(server, radio, scheduler, monkeypatch)

    assert isinstance(error, RuntimeError)
    message = str(error)
    assert HINT in message
    assert "(fallback" not in message
    assert "command '25 00'" in message or "command '26 00'" in message
    assert (
        parse_startup_abort_reason(message)
        is StartupAbortReason.CRITICAL_PATH_UNANSWERED
    )
    assert b"\x03" not in fake.sent[sent_before:]
    assert b"\x04" not in fake.sent[sent_before:]
    assert _store_value(radio, FREQ) != SUB_HZ


@pytest.mark.parametrize("model", ["IC-9700", "IC-7300"])
async def test_split_on_never_binds_the_plain_read(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    """Split observed ON: the plain 03 could carry the TX side; it is not sent."""

    radio = _radio(model, fallback=True if model == "IC-7300" else None)
    server, fake, scheduler = await _connected(radio, split=True)
    sent_before = len(fake.sent)

    error = await _run_gate(server, radio, scheduler, monkeypatch)

    assert isinstance(error, RuntimeError)
    assert "(fallback" not in str(error)
    assert b"\x03" not in fake.sent[sent_before:]
    assert _store_value(radio, FREQ) is None


async def test_one_failed_plain_read_goes_back_to_the_selected_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-sticky: 25 00, then 03 (silent too), then 25 00 again.

    The defect names both commands and keeps the reason code.
    """

    radio = _radio("IC-9700")
    server, fake, scheduler = await _connected(radio, plain=False)
    # No +1 for the fetch: the gate counts three real reads.
    radio._initial_main_freq_read_sent = False
    sent_before = len(fake.sent)

    error = await _run_gate(server, radio, scheduler, monkeypatch)

    assert isinstance(error, RuntimeError)
    reads = fake.freq_reads(sent_before)
    assert reads[:3] == [b"\x25\x00", b"\x03", b"\x25\x00"]
    message = str(error)
    assert "command '25 00' (fallback '03')" in message or (
        "command '26 00' (fallback '04')" in message
    )
    assert HINT in message
    assert (
        parse_startup_abort_reason(message)
        is StartupAbortReason.CRITICAL_PATH_UNANSWERED
    )


async def test_single_receiver_icom_starts_on_03_when_25_00_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IC-7300 (one receiver) with the fallback declared: no 07 D2 needed."""

    radio = _radio("IC-7300", fallback=True)
    # Only the selected-VFO reads are silent; 25 01 / 26 01 answer.
    server, fake, scheduler = await _connected(
        radio, d2=None, silent=(b"\x25\x00", b"\x26\x00")
    )

    error = await _run_gate(server, radio, scheduler, monkeypatch)

    assert error is None
    assert _store_value(radio, FREQ) == MAIN_HZ
    assert radio._selected_read_fallback.answered_by(FREQ) == "03"


async def test_profile_without_the_fallback_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No declaration: 25 00 silence aborts as before, no 03, no hint."""

    radio = _radio("IC-9700", fallback=False)
    server, fake, scheduler = await _connected(radio)
    sent_before = len(fake.sent)

    error = await _run_gate(server, radio, scheduler, monkeypatch)

    assert isinstance(error, RuntimeError)
    message = str(error)
    assert "firmware" not in message
    assert "(fallback" not in message
    assert b"\x03" not in fake.sent[sent_before:]
    assert b"\x04" not in fake.sent[sent_before:]


# ---------------------------------------------------------------------------
# Refusals and labels
# ---------------------------------------------------------------------------


async def _admissible_ic9700() -> tuple[IcomRadio, AcquisitionScheduler]:
    radio = _radio("IC-9700")
    WebServer(
        radio,
        WebConfig(host="127.0.0.1", port=0, discovery=False, await_initial_state=True),
    )
    scheduler = radio._acquisition_scheduler
    assert isinstance(scheduler, AcquisitionScheduler)
    radio._civ_runtime.advance_generation("connect")
    fake = _Radio(radio)
    await fake.send_civ(0x07, sub=0xD2)
    await fake.send_civ(0x0F)
    return radio, scheduler


def _plain_freq_refusal(radio: IcomRadio) -> object:
    cmd_map = radio._profile.command_map
    assert cmd_map is not None
    plain = acquisition_query_from_wire_tuple(cmd_map.get("get_freq"))
    return read_identity_for_query(plain, 0, radio._profile.supports_cmd29)


async def test_refused_plain_read_outside_the_fallback_stays_unmapped() -> None:
    """MOR-4384: an FA on a plain 03 the fallback did not send names no path."""

    radio, scheduler = await _admissible_ic9700()
    key = _plain_freq_refusal(radio)
    tracker = radio._civ_request_tracker
    tracker.restore_refused_reads([key])  # type: ignore[list-item]

    radio._civ_runtime._record_refused_reads()

    assert scheduler.consecutive_refusals(FREQ) == 0
    assert tracker.take_refused_reads() == (key,)


async def test_refused_plain_read_maps_to_the_path_while_the_fallback_is_active() -> (
    None
):
    radio, scheduler = await _admissible_ic9700()
    fallback = radio._selected_read_fallback
    primary = acquisition_query_resolver_for_profile(radio._profile)(FREQ)
    assert fallback.query_to_send(FREQ, primary) == primary
    plain = fallback.query_to_send(FREQ, primary)
    assert plain is not None and plain.command == 0x03
    key = _plain_freq_refusal(radio)
    tracker = radio._civ_request_tracker
    tracker.restore_refused_reads([key])  # type: ignore[list-item]

    radio._civ_runtime._record_refused_reads()

    assert scheduler.consecutive_refusals(FREQ) == 1
    assert tracker.take_refused_reads() == ()


@pytest.mark.parametrize("command", [0x00, 0x03], ids=["transceive-00", "broadcast-03"])
async def test_frame_not_addressed_to_core_never_labels_the_answer(
    command: int,
) -> None:
    """Only a reply addressed to Core labels; a broadcast frame answers no request."""

    radio, _scheduler = await _admissible_ic9700()
    fallback = radio._selected_read_fallback
    primary = acquisition_query_resolver_for_profile(radio._profile)(FREQ)
    fallback.query_to_send(FREQ, primary)
    assert fallback.query_to_send(FREQ, primary) != primary
    broadcast = bytes((0xFE, 0xFE, 0x00, radio._radio_addr, command))
    await radio._civ_runtime._route_civ_frame(
        parse_civ_frame(broadcast + bcd_encode(MAIN_HZ) + b"\xfd"),
        generation=radio._civ_epoch,
    )

    assert _store_value(radio, FREQ) == MAIN_HZ
    assert fallback.answered_by(FREQ) is None


# ---------------------------------------------------------------------------
# Only firmware that never answers falls back
# ---------------------------------------------------------------------------


async def test_healthy_radio_that_loses_one_25_00_frame_never_sends_03() -> None:
    """25 00 answered once in this generation: a lost frame keeps 25 00."""

    radio, _scheduler = await _admissible_ic9700()
    fake = _Radio(radio, silent=())
    await fake.send_civ(0x25, sub=0x00)
    assert _store_value(radio, FREQ) == MAIN_HZ
    fallback = radio._selected_read_fallback
    primary = acquisition_query_resolver_for_profile(radio._profile)(FREQ)

    # Two reads with nothing in between: the second 25 00 frame was lost.
    assert fallback.query_to_send(FREQ, primary) == primary
    assert fallback.query_to_send(FREQ, primary) == primary
    assert fallback.used_for(FREQ) is None


async def test_new_generation_on_old_firmware_still_falls_back() -> None:
    """The answered mark is per CI-V generation, like the selection."""

    radio, _scheduler = await _admissible_ic9700()
    await _Radio(radio, silent=()).send_civ(0x25, sub=0x00)
    fallback = radio._selected_read_fallback
    primary = acquisition_query_resolver_for_profile(radio._profile)(FREQ)

    radio._civ_runtime.advance_generation("reconnect")
    old_firmware = _Radio(radio)
    await old_firmware.send_civ(0x07, sub=0xD2)
    await old_firmware.send_civ(0x0F)
    await old_firmware.send_civ(0x25, sub=0x00)  # silent

    assert fallback.query_to_send(FREQ, primary) == primary
    plain = fallback.query_to_send(FREQ, primary)
    assert plain is not None and plain.command == 0x03


# ---------------------------------------------------------------------------
# Loader: closed key and value set
# ---------------------------------------------------------------------------

_RIGS_DIR = Path(__file__).parents[1] / "rigs"
_IC9700_FREQ_LINE = 'get_selected_freq = "get_freq"\n'


def _rig_variant(tmp_path: Path, rig: str, old: str, new: str) -> Path:
    for shared in _RIGS_DIR.glob("_*.toml"):
        shutil.copy(shared, tmp_path / shared.name)
    text = (_RIGS_DIR / f"{rig}.toml").read_text()
    assert text.count(old) == 1, (rig, old)
    path = tmp_path / f"{rig}.toml"
    path.write_text(text.replace(old, new))
    return path


_IC9700_NOTE_LINE = (
    'firmware_note = "IC-9700 firmware older than 1.10 does not answer this read; '
    'updating the radio firmware fixes it."\n'
)


@pytest.mark.parametrize(
    "old, new, match",
    [
        (
            _IC9700_FREQ_LINE,
            _IC9700_FREQ_LINE + 'get_band = "get_freq"\n',
            "unknown key 'get_band'",
        ),
        (
            _IC9700_FREQ_LINE,
            'get_selected_freq = "get_mode"\n',
            "get_selected_freq must be 'get_freq'",
        ),
        (_IC9700_NOTE_LINE, "firmware_note = 110\n", "firmware_note must be a string"),
    ],
    ids=["unknown-key", "wrong-pair", "non-string-note"],
)
def test_bad_fallback_declaration_is_a_load_error(
    tmp_path: Path, old: str, new: str, match: str
) -> None:
    with pytest.raises(RigLoadError, match=match):
        load_rig(_rig_variant(tmp_path, "ic9700", old, new))


def test_shipped_ic9700_declaration_loads(tmp_path: Path) -> None:
    """Not vacuous: the unchanged copy the variants start from loads."""

    path = _rig_variant(tmp_path, "ic9700", _IC9700_NOTE_LINE, _IC9700_NOTE_LINE)
    assert load_rig(path).selected_vfo_read_fallback == replace(
        _FALLBACK, firmware_note=_IC9700_NOTE_LINE.split('"')[1]
    )


def test_non_civ_profile_is_a_load_error(tmp_path: Path) -> None:
    for shared in _RIGS_DIR.glob("_*.toml"):
        shutil.copy(shared, tmp_path / shared.name)
    path = tmp_path / "ftx1.toml"
    path.write_text(
        (_RIGS_DIR / "ftx1.toml").read_text()
        + '\n[vfo.selected_vfo_read_fallback]\nget_selected_freq = "get_freq"\n'
    )
    with pytest.raises(RigLoadError, match="needs a CI-V profile"):
        load_rig(path)
