# mypy: disable-error-code=untyped-decorator
"""MOR-6459: how a release ended, as the radio itself reports it.

About a second after a release settled, the existing readback says one of
three things: the radio reads receive (confirmed), it still reads transmit, or
it cannot be known (unverified). The record only reports. It never sends,
refuses or blocks anything, and an accepted command alone confirms nothing.
What still follows from a transmit reading is ``test_managed_tx_released_key``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.diagnostics.contributors.radio import (
    RadioContributor,
    parse_managed_transmit_report,
)
from rigplane.runtime.managed_tx_authority import (
    NOT_TRANSMITTING_CHECK_DELAY_S,
    RADIO_TX_REFUSAL,
    RELEASE_CHECK_DELAY_S,
    ManagedTxAuthority,
    RadioTxReading,
    ReleaseVerdict,
    ShutdownResult,
)
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import (
    RELEASE_UNCONFIRMED_NOTICE,
    TX_STATE_UNKNOWN_LAST_ERROR,
    ActuationOperation,
    ActuationResult,
    ManagedTxIntentKind,
    ManagedTxOutcome,
)
from rigplane.runtime.tx_interlock import RfState, resolve_rf_state
from test_managed_tx_authority import _Answering, _owed_release, _retry_ticks
from test_managed_tx_not_transmitting import (
    FakeClock,
    FakeLane,
    FakeProbe,
    LegacyProbe,
    StubActuator,
    _authority,
    _ptt_store,
)

KEYED_AT = 100.0
RELEASED_AT = 105.0
CHECK_AT = RELEASED_AT + RELEASE_CHECK_DELAY_S


class _NoReadbackProbe(FakeProbe):
    """A radio whose profile declares no TX readback (TX-500, X6100)."""

    def tx_readback_supported(self) -> bool:
        return False


async def _released(probe: object) -> tuple[ManagedTxAuthority, FakeClock, FakeLane]:
    managed, clock, lane = _authority(probe)
    clock.now = KEYED_AT
    assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
    clock.now = RELEASED_AT
    assert await managed.ptt_up("owner") is ManagedTxOutcome.ACCEPTED
    return managed, clock, lane


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tx", "observed_at", "reading", "verdict"),
    [
        pytest.param(
            False,
            RELEASED_AT + 0.3,
            RadioTxReading.RECEIVE,
            ReleaseVerdict.CONFIRMED,
            id="reads-receive",
        ),
        pytest.param(
            True,
            RELEASED_AT + 0.3,
            RadioTxReading.TRANSMIT,
            ReleaseVerdict.STILL_TRANSMITTING,
            id="still-reads-transmit",
        ),
        pytest.param(
            False,
            RELEASED_AT - 0.1,
            RadioTxReading.NO_ANSWER,
            ReleaseVerdict.UNVERIFIED,
            id="receive-read-before-the-release-settled",
        ),
        pytest.param(
            None,
            None,
            RadioTxReading.NO_ANSWER,
            ReleaseVerdict.UNVERIFIED,
            id="radio-never-answers",
        ),
    ],
)
async def test_the_radios_own_reading_decides(
    tx: bool | None,
    observed_at: float | None,
    reading: RadioTxReading,
    verdict: ReleaseVerdict,
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = FakeProbe()
    managed, clock, lane = await _released(probe)
    try:
        if tx is not None and observed_at is not None:
            probe.observe(observed_at, tx=tx)
        sent = len(lane.effects)

        clock.now = CHECK_AT - 0.01
        await managed._process_due()
        assert (await managed.snapshot()).last_release is None

        clock.now = CHECK_AT
        caplog.clear()
        with caplog.at_level(logging.INFO, "rigplane.runtime.managed_tx_authority"):
            await managed._process_due()
        after = await managed.snapshot()
        record = after.last_release
        assert record is not None
        assert record.result is ActuationResult.ACCEPTED
        assert (record.reading, record.verdict) == (reading, verdict)
        # One line, a warning only for a radio that still transmits.
        assert [r.levelno for r in caplog.records] == [
            logging.WARNING
            if verdict is ReleaseVerdict.STILL_TRANSMITTING
            else logging.INFO
        ]
        # Nothing sent, owed or shown as a fault; a notice only for a radio
        # that still transmits (MOR-7023).
        assert len(lane.effects) == sent
        assert after.state.release_required is False
        assert after.state.last_error is None
        assert after.state.notice == (
            RELEASE_UNCONFIRMED_NOTICE
            if verdict is ReleaseVerdict.STILL_TRANSMITTING
            else None
        )
    finally:
        await managed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("readback", "verdict"),
    [
        pytest.param(None, ReleaseVerdict.UNVERIFIED, id="echo-only"),
        pytest.param(True, ReleaseVerdict.STILL_TRANSMITTING, id="tx-before-echo"),
        pytest.param(False, ReleaseVerdict.CONFIRMED, id="rx-after-echo"),
    ],
)
async def test_release_verdict_uses_readback_even_when_ptt_was_echoed(
    tmp_path: Path, readback: bool | None, verdict: ReleaseVerdict
) -> None:
    store, store_clock = _ptt_store("poll_response", value=False, at=KEYED_AT)
    ptt = FieldPath.global_("tx_state", "ptt")
    composition = ManagedTxComposition(StubActuator(), config_path=tmp_path / "tx.json")
    await composition.bind_state_store(store)
    managed, clock, lane = await _released(composition)
    try:
        if readback is True:
            store.apply(
                Observation(
                    ptt,
                    True,
                    SourceMetadata(source="poll_response", provider="test"),
                    RELEASED_AT + 0.1,
                    max_age=2.0,
                )
            )
        store.apply(
            Observation(
                ptt,
                False,
                SourceMetadata(source="write_echo", provider="test"),
                RELEASED_AT + 0.2,
                max_age=2.0,
            )
        )
        if readback is False:
            store.apply(
                Observation(
                    ptt,
                    False,
                    SourceMetadata(source="poll_response", provider="test"),
                    RELEASED_AT + 0.3,
                    max_age=2.0,
                )
            )
        sent = len(lane.effects)
        store_clock.advance(CHECK_AT - KEYED_AT)
        clock.now = CHECK_AT
        await managed._process_due()
        projection = await managed.snapshot()
        assert projection.last_release is not None
        assert projection.last_release.verdict is verdict
        assert not projection.state.release_required
        assert len(lane.effects) == sent
        assert composition.authority.radio_tx_refusal_nowait() is None
        if readback is True:
            store_clock.advance(1.15)
            assert resolve_rf_state(store.snapshot()) is RfState.RX
            assert not composition.radio_tx_since(RELEASED_AT)
            assert not composition.radio_rx_since(RELEASED_AT)
    finally:
        await managed.close()
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
async def test_key_echo_sets_control_state_without_confirming_transmission(
    tmp_path: Path,
) -> None:
    store, store_clock = _ptt_store("poll_response", value=False, at=KEYED_AT)
    composition = ManagedTxComposition(StubActuator(), config_path=tmp_path / "tx.json")
    await composition.bind_state_store(store)
    managed, clock, lane = _authority(composition)
    try:
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        store.apply(
            Observation(
                FieldPath.global_("tx_state", "ptt"),
                True,
                SourceMetadata(source="write_echo", provider="test"),
                KEYED_AT + 0.1,
                max_age=2.0,
            )
        )
        store_clock.advance(NOT_TRANSMITTING_CHECK_DELAY_S)
        clock.now = KEYED_AT + NOT_TRANSMITTING_CHECK_DELAY_S
        await managed._process_due()
        projection = await managed.snapshot()
        assert projection.state.notice == TX_STATE_UNKNOWN_LAST_ERROR
        assert projection.state.intent.kind is ManagedTxIntentKind.PTT
        assert len(lane.effects) == 1
        assert composition.authority.radio_tx_refusal_nowait() == RADIO_TX_REFUSAL
    finally:
        await managed.ptt_up("owner")
        await managed.close()
        await composition.shutdown(asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", [_NoReadbackProbe(), LegacyProbe(), None])
async def test_a_radio_without_readback_is_never_called_confirmed(
    probe: object,
) -> None:
    if isinstance(probe, FakeProbe):
        probe.observe(RELEASED_AT + 0.3, tx=False)
    managed, clock, _ = await _released(probe)
    try:
        clock.now = CHECK_AT
        await managed._process_due()
        record = (await managed.snapshot()).last_release
        assert record is not None
        assert record.reading is RadioTxReading.UNAVAILABLE
        assert record.verdict is ReleaseVerdict.UNVERIFIED
    finally:
        await managed.close()


@pytest.mark.asyncio
async def test_a_new_key_is_admitted_and_closes_the_open_check() -> None:
    """The next over's transmit reading must not be blamed on this release."""
    probe = FakeProbe()
    managed, clock, lane = await _released(probe)
    try:
        clock.now = RELEASED_AT + 0.4
        assert await managed.ptt_down("owner") is ManagedTxOutcome.ACCEPTED
        assert lane.effects[-1].operation is ActuationOperation.PTT_ON
        probe.observe(RELEASED_AT + 0.6, tx=True)
        clock.now = CHECK_AT + 1.0
        await managed._process_due()
        after = await managed.snapshot()
        assert after.last_release is not None
        assert after.last_release.reading is None
        assert after.last_release.verdict is ReleaseVerdict.UNVERIFIED
        assert after.state.intent.kind is ManagedTxIntentKind.PTT
        await managed.ptt_up("owner")
    finally:
        await managed.close()


@pytest.mark.asyncio
async def test_clean_shutdown_records_a_pending_check_as_unverified(
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = FakeProbe()
    managed, clock, lane = await _released(probe)
    attempt = lane.effects[-1].token.attempt_id
    clock.now = RELEASED_AT + 0.2
    probe.observe(clock.now, tx=False)

    async def retire(_generation: int) -> None:
        pass

    with caplog.at_level(logging.INFO, "rigplane.runtime.managed_tx_authority"):
        result = await managed.shutdown(
            retire_provider=retire, termination=asyncio.Event()
        )
    assert result is ShutdownResult.DRAINED
    record = (await managed.snapshot()).last_release
    assert record is not None
    assert (record.attempt_id, record.verdict) == (attempt, ReleaseVerdict.UNVERIFIED)
    message = f"managed TX release attempt {attempt}: unverified"
    assert sum(line.startswith(message) for line in caplog.messages) == 1
    assert len(lane.effects) == 2


@pytest.mark.asyncio
async def test_second_force_off_records_the_displaced_check(
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = FakeProbe()
    managed, clock, lane = _authority(probe)
    try:
        clock.now = RELEASED_AT
        assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
        first = lane.effects[-1].token.attempt_id
        probe.observe(RELEASED_AT + 0.1, tx=True)
        clock.now = RELEASED_AT + 0.2
        with caplog.at_level(logging.INFO, "rigplane.runtime.managed_tx_authority"):
            assert await managed.force_off() is ManagedTxOutcome.ACCEPTED
        second = lane.effects[-1].token.attempt_id
        assert second != first
        message = f"managed TX release attempt {first}: unverified"
        assert sum(line.startswith(message) for line in caplog.messages) == 1

        probe.observe(RELEASED_AT + 0.3, tx=False)
        clock.now += RELEASE_CHECK_DELAY_S
        await managed._process_due()
        record = (await managed.snapshot()).last_release
        assert record is not None
        assert (record.attempt_id, record.verdict) == (second, ReleaseVerdict.CONFIRMED)
        assert len(lane.effects) == 2
    finally:
        await managed.close()


@pytest.mark.asyncio
async def test_a_release_given_up_on_is_recorded_too() -> None:
    """The radio never confirms the command and still reads transmit."""
    managed, clock, wakeup, _ = await _owed_release(_Answering(True))
    try:
        await _retry_ticks(clock, wakeup, 10)
        after = await managed.snapshot()
        assert after.state.notice == "release_unconfirmed"
        record = after.last_release
        assert record is not None
        assert record.result is ActuationResult.UNCERTAIN
        assert record.verdict is ReleaseVerdict.STILL_TRANSMITTING
    finally:
        await managed.close()


@pytest.mark.asyncio
async def test_the_scheduler_wakes_for_the_check() -> None:
    managed, clock, _ = await _released(FakeProbe())
    try:
        assert managed._next_due_locked() == pytest.approx(CHECK_AT)
        clock.now = CHECK_AT
        await managed._process_due()
        # Only the key's own time limit is left (MOR-7023).
        assert managed._next_due_locked() == pytest.approx(KEYED_AT + 10.0)
    finally:
        await managed.close()


@pytest.mark.asyncio
async def test_the_support_report_carries_the_record(tmp_path: Path) -> None:
    probe = FakeProbe()
    managed, clock, _ = await _released(probe)
    radio = SimpleNamespace(_managed_tx_composition=SimpleNamespace(authority=managed))

    def report() -> object:
        RadioContributor().contribute(SimpleNamespace(radio=radio), tmp_path)  # type: ignore[arg-type]
        payload = json.loads((tmp_path / "radio.json").read_text())
        return parse_managed_transmit_report(payload["managed_transmit"])[
            "last_release"
        ]

    try:
        assert report() is None
        probe.observe(RELEASED_AT + 0.3, tx=True)
        clock.now = CHECK_AT
        await managed._process_due()
        assert report() == {
            "verdict": "still_transmitting",
            "command": "accepted",
            "reading": "transmit",
        }
    finally:
        await managed.close()


def test_a_report_from_before_this_field_still_reads() -> None:
    old = {"release_required": False, "last_error": None, "notice": None}
    assert parse_managed_transmit_report(old)["last_release"] is None
