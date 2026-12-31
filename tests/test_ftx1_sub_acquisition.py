"""FTX-1 SUB-receiver acquisition while the radio is in single receive.

Bench 2026-09-17 (MOR-2511, acceptance build 65c1fe05): with SUB selected, the
server's ``sub`` object carried no observed state -- ``freqHz: 0``,
``filterWidth: null``, meter 0, field status ``unavailable`` / ``undeclared``.

Bench 2026-09-18 (MOR-2511 comment, 01:22Z): in single receive (``FR01``)
each paired command probed answered SUB's own value with MAIN untouched --
mode, width, AF, RF gain, squelch and repeater shift among them.

The tests below drive the production observation adapter against the real
FTX-1 profile and a mock CAT transport with dual receive observed OFF -- the
bench condition.
"""
# mypy: disable-error-code=untyped-decorator

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.acquisition_scheduler import AcquisitionScheduler
from rigplane.core.state_store import StateStore
from rigplane.rig_loader import load_rig
from rigplane.web.web_startup import _abort_on_startup_defect

from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio

_RIGS_DIR = Path(__file__).parents[1] / "rigs"

_MAIN_FREQ = FieldPath.active("main", "freq_mode", "freq_hz")
_SUB_FREQ = FieldPath.active("sub", "freq_mode", "freq_hz")
_SUB_MODE = FieldPath.active("sub", "freq_mode", "mode")
_SUB_FILTER_WIDTH = FieldPath.active("sub", "freq_mode", "filter_width")
_MAIN_FILTER_WIDTH = FieldPath.active("main", "freq_mode", "filter_width")
_SUB_S_METER = FieldPath.receiver("sub", "meters", "s_meter")
_SUB_AF = FieldPath.receiver("sub", "operator_controls", "af_level")
_SUB_RF = FieldPath.receiver("sub", "operator_controls", "rf_gain")
_SUB_SQL = FieldPath.receiver("sub", "operator_controls", "squelch")
_SUB_SHIFT = FieldPath.receiver("sub", "operator_controls", "repeater_shift")
_MAIN_AF = FieldPath.receiver("main", "operator_controls", "af_level")
_MAIN_RF = FieldPath.receiver("main", "operator_controls", "rf_gain")
_MAIN_SQL = FieldPath.receiver("main", "operator_controls", "squelch")
_MAIN_SHIFT = FieldPath.receiver("main", "operator_controls", "repeater_shift")
_SUB_NB_LEVEL = FieldPath.receiver("sub", "operator_controls", "nb_level")
_SUB_NB = FieldPath.receiver("sub", "operator_toggles", "nb")
_SUB_NR_LEVEL = FieldPath.receiver("sub", "operator_controls", "nr_level")
_SUB_NR = FieldPath.receiver("sub", "operator_toggles", "nr")
_SUB_AUTO_NOTCH = FieldPath.receiver("sub", "operator_toggles", "auto_notch")
_SUB_MANUAL_NOTCH = FieldPath.receiver("sub", "operator_toggles", "manual_notch")
_SUB_MANUAL_NOTCH_FREQ = FieldPath.receiver(
    "sub", "operator_controls", "manual_notch_freq"
)
_SUB_IF_SHIFT = FieldPath.receiver("sub", "operator_controls", "if_shift")
_SUB_NARROW = FieldPath.receiver("sub", "operator_toggles", "narrow")
_SUB_AGC = FieldPath.receiver("sub", "operator_controls", "agc")
_MAIN_NB_LEVEL = FieldPath.receiver("main", "operator_controls", "nb_level")
_MAIN_IF_SHIFT = FieldPath.receiver("main", "operator_controls", "if_shift")
_MAIN_NARROW = FieldPath.receiver("main", "operator_toggles", "narrow")
_MAIN_AGC = FieldPath.receiver("main", "operator_controls", "agc")

# SUB on 144.500 MHz USB, Table 5 width code 14 (2450 Hz — 2508-C codes
# count from 01), raw meter 78 (the -36 dBm / S5 calibration point).
# ``SM1;`` answers
# with the side digit echoed 0 -- the firmware quirk from f18b397f that the
# profile's parse template absorbs.
# The mock transport answers WITHOUT the trailing ";" -- the radio's query
# path adds the frame terminator itself (same convention as
# tests/test_ftx1_radio.py).
_CAT_ANSWERS = {
    "FA;": "FA014043200",
    "FB;": "FB144500000",
    "MD0;": "MD02",
    "MD1;": "MD12",
    "SH0;": "SH0020",
    "SH1;": "SH1014",
    "RI0;": "RI00000000",
    "SM0;": "SM0000",
    "SM1;": "SM0078",
    "FT;": "FT0",
    "TX;": "TX0",
    # Slow-tier answers. The AG/RG/SQ/OS/GT MAIN/SUB pairs are the
    # bench-probe rows of 2026-09-18 (MOR-2511 comment, 01:22Z): SUB differs
    # from MAIN on every pair, so an assertion on the SUB path cannot pass on
    # a MAIN echo. The remaining entries are minimal parseable answers for the
    # other reads ``poll_slow_controls`` issues on this profile.
    "FR;": "FR01",
    "AG0;": "AG0000",
    "AG1;": "AG1020",
    "RG0;": "RG0255",
    "RG1;": "RG1225",
    "SQ0;": "SQ0000",
    "SQ1;": "SQ1025",
    "OS0;": "OS03",
    "OS1;": "OS11",
    "PA0;": "PA00",
    "GT0;": "GT06",
    "GT1;": "GT11",
    "IS0;": "IS00+0000",
    "IS1;": "IS10+0200",
    "NA0;": "NA00",
    "NA1;": "NA11",
    "NL0;": "NL0000",
    "NL1;": "NL1003",
    "RL0;": "RL000",
    "RL1;": "RL105",
    "BC0;": "BC00",
    "BC1;": "BC11",
    "BP00;": "BP00000",
    "BP10;": "BP10001",
    "BP11;": "BP11120",
    "CT0;": "CT00",
    "CN00;": "CN00008",
    # Tone SUB answers (MOR-2111): CT1 reports TSQL (2) where MAIN CT0
    # reports OFF, CN10 reports tone index 15 (110.9 Hz) where MAIN CN00
    # reports index 8 (88.5 Hz). This file asserts no tone path — the
    # answers exist only so the fake transport can serve the CT/CN reads
    # ``poll_slow_controls`` now issues without failing.
    "CT1;": "CT12",
    "CN10;": "CN10015",
    "VS;": "VS0",
    "CS;": "CS0",
    "RM8;": "RM8080020",
    "RM7;": "RM7010000",
}


def _bench_radio() -> YaesuCatRadio:
    """A YaesuCatRadio on the existing mock-transport fake, answers above."""
    radio = YaesuCatRadio("/dev/null", profile=load_rig(_RIGS_DIR / "ftx1.toml"))
    radio._transport._connected = True
    radio._transport.query = AsyncMock(
        side_effect=lambda command: _CAT_ANSWERS[command]
    )
    return radio


class _BenchWire:
    """A scripted CAT wire the real transport runs on (MOR-3677).

    Only the wire is faked: the writer records each request body, the
    reader serves ``_CAT_ANSWERS``, with chosen commands first receiving
    scripted stale lines — the wire the owner's bench showed, where the
    late MAIN ``NA0;`` answer (``NA00;``) rides inside the ``NA1;``
    window. The transport's reply pairing runs for real, so a stale line
    the pairing should skip is skipped by the pairing, not by a mock.
    """

    def __init__(
        self,
        answers: Mapping[str, str],
        stale: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        # Both tables are keyed by the request body WITHOUT its ";"
        # terminator — the same normalisation the writer applies when it
        # records each outgoing request, so every query the radio issues
        # (poll_medium's frequency read first) finds its scripted answer.
        self._answers = {cmd.rstrip(";"): body for cmd, body in answers.items()}
        self._stale = {
            cmd.rstrip(";"): list(lines) for cmd, lines in (stale or {}).items()
        }
        self._pending_body: str | None = None
        self.reader = self._Reader(self)
        self.writer = self._Writer(self)

    def _next_line(self) -> bytes:
        """The next wire line for the pending request, or silence."""
        body = self._pending_body
        if body is None:
            raise asyncio.TimeoutError("wire silence")
        if self._stale.get(body):
            return (self._stale[body].pop(0) + ";").encode("ascii")
        self._pending_body = None  # the request is answered; reads go quiet
        answer = self._answers.get(body)
        if answer is None:
            raise asyncio.TimeoutError("wire silence")
        return (answer + ";").encode("ascii")

    class _Reader:
        """Reader half: serves the scripted lines as ';'-terminated bytes."""

        def __init__(self, wire: _BenchWire) -> None:
            self._wire = wire

        async def readuntil(self, separator: bytes) -> bytes:
            return self._wire._next_line()

    class _Writer:
        """Writer half: records the last request body written."""

        def __init__(self, wire: _BenchWire) -> None:
            self._wire = wire

        def write(self, data: bytes) -> None:
            self._wire._pending_body = data.decode("ascii").rstrip(";")

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            pass

        async def wait_closed(self) -> None:
            pass


def _bench_radio_on_wire(
    stale: Mapping[str, Sequence[str]] | None = None,
) -> YaesuCatRadio:
    """A YaesuCatRadio whose real transport sits on the scripted wire."""
    radio = YaesuCatRadio("/dev/null", profile=load_rig(_RIGS_DIR / "ftx1.toml"))
    wire = _BenchWire(_CAT_ANSWERS, stale)
    radio._transport._reader = wire.reader  # type: ignore[assignment]
    radio._transport._writer = wire.writer  # type: ignore[assignment]
    radio._transport._connected = True
    return radio


def _single_receive_store() -> StateStore:
    """The bench condition: FR observed OFF and both receivers in USB."""
    store = StateStore()
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "dual_watch"),
            value=False,
            source=SourceMetadata(source="yaesu_poll_response", provider="yaesu_cat"),
            timestamp_monotonic=0.0,
        )
    )
    source = SourceMetadata(source="yaesu_poll_response", provider="yaesu_cat")
    for mode_path in (FieldPath.active("main", "freq_mode", "mode"), _SUB_MODE):
        store.apply(
            Observation(
                path=mode_path,
                value="USB",
                source=source,
                timestamp_monotonic=0.0,
            )
        )
    return store


@pytest.mark.asyncio
async def test_sub_state_is_acquired_in_single_receive() -> None:
    radio = _bench_radio()
    store = _single_receive_store()
    radio._state_store = store

    adapter = YaesuObservationAdapter.from_radio(radio)
    for observation in await adapter.poll_medium():
        store.apply(observation)
    for observation in await adapter.poll_rx_meters():
        store.apply(observation)

    snapshot = store.snapshot()
    assert snapshot.field(_SUB_FREQ).value == 144_500_000
    assert snapshot.field(_SUB_MODE).value == "USB"
    # MOR-2803: the bench radio answers ``NA1;`` with narrow ON, and the
    # width clause declares the SUB width absent while SUB's NARROW is on —
    # the medium pass primes the toggle before the width read
    # (``_prime_narrow_clause``), so the clause resolves here and no ``SH1;``
    # goes out: the width is withheld, not merely delayed behind an unobserved
    # clause. MAIN's NARROW reads off (``NA00``), so MAIN's width is read.
    with pytest.raises(KeyError):
        snapshot.field(_SUB_FILTER_WIDTH)
    # Priming resolves the SUB clause in this pass, so no ``SH1;`` goes out
    # and the width stays withheld behind the narrow-ON declaration, not
    # behind an unresolved clause.
    commands = [call.args[0] for call in radio._transport.query.await_args_list]
    assert snapshot.field(_SUB_NARROW).value is True
    assert "SH1;" not in commands
    # MAIN's NARROW reads off (``NA00``), so MAIN's width is read (USB
    # Table 5 code 20 → 3000 Hz).
    assert snapshot.field(_MAIN_FILTER_WIDTH).value == 3000
    assert snapshot.field(_SUB_S_METER).value == -36


@pytest.mark.asyncio
async def test_sub_zero_frequency_reply_is_published_unknown() -> None:
    """MOR-6818: SUB sat on a MEMORY channel while the UI showed .000.000
    for a radio whose frequency never changed.

    The repo's CAT evidence does not say what ``FB;`` answers with SUB in
    memory mode (fixtures only show VFO answers, the 2508-C PDF is not
    committed, ``OI`` is unimplemented), so the backend must not publish
    what it cannot prove: a 0 Hz reply decodes — the radio answered — but
    publishes as unknown, and the served leaf stays null (MOR-2513)
    instead of 0. The medium pass runs through the production scheduler
    path: no defect is recorded (the startup gate's abort check passes),
    SUB's frequency counts as answered, MAIN keeps its reading, and the
    reads after SUB's frequency (mode, PTT) still run.
    """
    radio = _bench_radio()
    radio._acquisition_scheduler = AcquisitionScheduler(
        profile=radio.profile.state_acquisition
    )
    scheduler = radio._acquisition_scheduler
    answers = {**_CAT_ANSWERS, "FB;": "FB000000000"}
    radio._transport.query = AsyncMock(side_effect=lambda command: answers[command])
    store = _single_receive_store()
    radio._state_store = store

    # Not a vacuous gate assertion below: the gate waits on SUB's
    # frequency while it stays unanswered.
    assert _SUB_FREQ in scheduler.unobserved_startup_paths(())

    adapter = YaesuObservationAdapter.from_radio(radio)
    observations = await adapter.poll_medium()
    for observation in observations:
        store.apply(observation)

    by_path = {observation.path: observation.value for observation in observations}
    assert by_path[_SUB_FREQ] is None
    snapshot = store.snapshot()
    assert snapshot.field(_SUB_FREQ).value is None
    assert snapshot.field(_MAIN_FREQ).value == 14_043_200
    assert snapshot.field(_SUB_MODE).value == "USB"
    commands = [call.args[0] for call in radio._transport.query.await_args_list]
    assert "MD1;" in commands
    assert "TX;" in commands
    assert scheduler.startup_defect is None
    _abort_on_startup_defect(scheduler)
    observed = tuple(field.path for field in snapshot.fields)
    assert _SUB_FREQ not in scheduler.unobserved_startup_paths(observed)

    # A second zero pass on a store holding unknown stays crash-free: an
    # unknown frequency selects no preamp band group (the FTX-1 declares
    # them), so the follower keeps the preamp's last step.
    repeat = await adapter.poll_medium()
    for observation in repeat:
        store.apply(observation)
    assert store.snapshot().field(_SUB_FREQ).value is None


@pytest.mark.asyncio
async def test_read_freq_returns_zero_hz_reply() -> None:
    """MOR-6818: a 0 Hz reply decodes — the radio answered. Unknown is
    published where state is published, never raised here."""
    radio = _bench_radio()
    radio._transport.query = AsyncMock(return_value="FB000000000")
    assert await radio.read_freq(1) == 0


@pytest.mark.asyncio
async def test_sub_narrow_survives_a_stale_main_narrow_reply() -> None:
    """MOR-3677: the late MAIN narrow answer riding inside the ``NA1;``
    window is skipped by pairing, not parsed as the SUB answer.

    The owner's bench logged six ``declared read defect`` events a day as
    ``declared read 'sub.narrow' ... command 'NA1{state};'; frame 'NA00;'``:
    the transport's digit-stripped prefix (``NA``) accepted the stale MAIN
    reply and the parser then failed. On the real transport's pairing the
    stale frame is skipped (``stale_lines_skipped``) and the SUB narrow
    state comes from the matching ``NA11;`` — a declared-read defect would
    have dropped exactly that field (``_safe_read`` skips the path)."""
    radio = _bench_radio_on_wire(stale={"NA1;": ["NA00"]})
    store = _single_receive_store()
    radio._state_store = store

    adapter = YaesuObservationAdapter.from_radio(radio)
    for observation in await adapter.poll_medium():
        store.apply(observation)

    snapshot = store.snapshot()
    assert snapshot.field(_SUB_NARROW).value is True
    assert radio._transport.stats.stale_lines_skipped == 1


@pytest.mark.asyncio
async def test_sub_width_is_read_in_the_same_pass_when_narrow_reports_off() -> None:
    """MOR-2803 priming: with SUB's NARROW unobserved and reporting OFF
    (``NA10``), the medium pass primes the toggle first
    (``_prime_narrow_clause``) and reads SUB's width in that same pass —
    the clause resolves, so the width is not withheld behind an unobserved
    clause until the slow lane observes the toggle."""

    radio = _bench_radio()
    answers = {**_CAT_ANSWERS, "NA1;": "NA10"}
    radio._transport.query = AsyncMock(side_effect=lambda command: answers[command])
    store = _single_receive_store()
    radio._state_store = store

    adapter = YaesuObservationAdapter.from_radio(radio)
    for observation in await adapter.poll_medium():
        store.apply(observation)

    snapshot = store.snapshot()
    assert snapshot.field(_SUB_NARROW).value is False
    # USB Table 5 code 14 → 2450 Hz, read in this pass.
    assert snapshot.field(_SUB_FILTER_WIDTH).value == 2450
    commands = [call.args[0] for call in radio._transport.query.await_args_list]
    assert "SH1;" in commands


@pytest.mark.asyncio
async def test_sub_operator_controls_are_acquired_in_single_receive() -> None:
    """The four controls MOR-2511 slice D ungated are read on the slow tier
    with dual receive OFF, each answering SUB's own value (bench 2026-09-18
    pairs in ``_CAT_ANSWERS``), not MAIN's."""

    radio = _bench_radio()
    store = _single_receive_store()
    radio._state_store = store

    adapter = YaesuObservationAdapter.from_radio(radio)
    for observation in await adapter.poll_slow_controls():
        store.apply(observation)

    snapshot = store.snapshot()
    assert snapshot.field(_SUB_AF).value == pytest.approx(20 / 255)
    assert snapshot.field(_MAIN_AF).value == pytest.approx(0 / 255)
    assert snapshot.field(_SUB_RF).value == pytest.approx(225 / 255)
    assert snapshot.field(_MAIN_RF).value == pytest.approx(255 / 255)
    assert snapshot.field(_SUB_SQL).value == pytest.approx(25 / 255)
    assert snapshot.field(_MAIN_SQL).value == pytest.approx(0 / 255)
    assert snapshot.field(_SUB_SHIFT).value == 1
    assert snapshot.field(_MAIN_SHIFT).value == 3


@pytest.mark.asyncio
async def test_sub_dsp_controls_are_acquired_in_single_receive() -> None:
    """The nine DSP paths slice C declares, plus the SUB AGC twin (slice B),
    are read on the slow tier with dual receive OFF, each answering SUB's
    own value (bench 2026-09-18 pairs in ``_CAT_ANSWERS``), not MAIN's."""

    radio = _bench_radio()
    store = _single_receive_store()
    radio._state_store = store

    adapter = YaesuObservationAdapter.from_radio(radio)
    for observation in await adapter.poll_slow_controls():
        store.apply(observation)

    snapshot = store.snapshot()
    assert snapshot.field(_SUB_NB_LEVEL).value == 3
    assert snapshot.field(_SUB_NB).value is True
    assert snapshot.field(_SUB_NR_LEVEL).value == 5
    assert snapshot.field(_SUB_NR).value is True
    assert snapshot.field(_SUB_AUTO_NOTCH).value is True
    assert snapshot.field(_SUB_MANUAL_NOTCH).value is True
    assert snapshot.field(_SUB_MANUAL_NOTCH_FREQ).value == 120
    assert snapshot.field(_SUB_IF_SHIFT).value == 200
    assert snapshot.field(_SUB_NARROW).value is True
    assert snapshot.field(_SUB_AGC).value == 1
    # MAIN contrasts from the same probe rows: a MAIN echo cannot pass.
    assert snapshot.field(_MAIN_NB_LEVEL).value == 0
    assert snapshot.field(_MAIN_IF_SHIFT).value == 0
    assert snapshot.field(_MAIN_NARROW).value is False
    assert snapshot.field(_MAIN_AGC).value == 6
