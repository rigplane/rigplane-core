"""Rigctld write-intent coverage for the shared TX interlock policy."""

import logging
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from rigplane.capabilities import CAP_RIT
from rigplane.core.command_service import CommandExecutor, CommandServiceResult
from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    CommandLifecycleEvent,
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_diagnostics import StateDiagnosticsRecorder
from rigplane.core.state_store import (
    FreshnessClock,
    FreshnessState,
    StateSnapshot,
    StateStore,
)
from rigplane.core.tx_interlock_contract import TxInterlockDisposition
from rigplane.exceptions import TimeoutError as RigplaneTimeoutError
from rigplane.radio_state import RadioState
from rigplane.rigctld.contract import (
    COMMAND_TABLE,
    ClientSession,
    HamlibError,
    RigctldCommand,
    RigctldConfig,
    RigctldResponse,
)
from rigplane.rigctld.handler import RigctldHandler, _classify_rigctld_tx_intent
from rigplane.rigctld.protocol import format_response, parse_line
from rigplane.runtime import _poller_types as commands, tx_interlock
from rigplane.testing.timing import VirtualClock


def _intent(name: str, **params: object) -> CommandIntent:
    return CommandIntent(id="test", name=name, params=params, source="rigctld")


def test_material_intents_use_shared_policy() -> None:
    cases = (
        (_intent("set_freq", freq_hz=1), commands.SetFreq, "tx-safe", "frequency"),
        (
            _intent("set_split_freq", freq_hz=1),
            commands.SetFreq,
            "tx-safe",
            "frequency",
        ),
        (_intent("set_mode", mode="USB"), commands.SetMode, "tx-safe", "mode"),
        (
            _intent("set_split_mode", mode=1),
            commands.SetMode,
            "tx-safe",
            "mode",
        ),
        (_intent("set_ptt", ptt=False), commands.PttOff, "always-pass", "ptt-off"),
        (_intent("set_ptt", ptt=True), commands.PttOn, "block", "ptt-on"),
        (_intent("set_rit", hz=50), commands.SetRitFrequency, "tx-safe", "rit-xit"),
        (_intent("set_xit", hz=-50), commands.SetRitFrequency, "tx-safe", "rit-xit"),
        (
            _intent("set_vfo", vfo="VFOA"),
            commands.SelectVfo,
            "tx-safe",
            "vfo-select",
        ),
        (_intent("set_split_vfo", on=True), commands.SetSplit, "defer", "vfo-topology"),
        (
            _intent("send_raw", frame_bytes=b"\xfe\xfd"),
            commands.SendCiv,
            "block",
            "raw-civ",
        ),
    )
    for intent, command_type, disposition, family in cases:
        classified = _classify_rigctld_tx_intent(intent)
        assert isinstance(classified.command, command_type)
        assert classified.disposition.value == disposition
        assert classified.family is not None
        assert classified.family.value == family


def test_all_current_level_setters_are_typed_tx_safe() -> None:
    levels = "RFPOWER AF RF SQL NR NB COMP MICGAIN MONITOR_GAIN KEYSPD CWPITCH PREAMP ATT NOTCHF IFSHIFT".split()
    type_names = "SetPower SetAfLevel SetRfGain SetSquelch SetNRLevel SetNBLevel SetCompressorLevel SetMicGain SetMonitorGain SetKeySpeed SetCwPitch SetPreamp SetAttenuator SetNotchFilter SetIfShift".split()
    for level, type_name in zip(levels, type_names, strict=True):
        classified = _classify_rigctld_tx_intent(
            _intent("set_level", level=level, value=1)
        )
        assert isinstance(classified.command, getattr(commands, type_name))
        assert classified.disposition is TxInterlockDisposition.TX_SAFE
        assert classified.family is None


def test_all_current_function_setters_use_shared_policy() -> None:
    funcs = "NB NR COMP VOX TONE TSQL ANF LOCK MON APF AGC".split()
    type_names = "SetNB SetNR SetCompressor SetVox SetRepeaterTone SetRepeaterTsql SetAutoNotch SetDialLock SetMonitor SetAudioPeakFilter SetAgc".split()
    for func, type_name in zip(funcs, type_names, strict=True):
        classified = _classify_rigctld_tx_intent(
            _intent("set_func", func=func, on=True)
        )
        assert isinstance(classified.command, getattr(commands, type_name))
        assert classified.disposition is TxInterlockDisposition.TX_SAFE

    for func, on, disposition in (
        ("TUNER", False, "always-pass"),
        ("TUNER", True, "block"),
        ("SPLIT", True, "defer"),
    ):
        assert (
            _classify_rigctld_tx_intent(
                _intent("set_func", func=func, on=on)
            ).disposition.value
            == disposition
        )


def test_protocol_inventory_aliases_and_wire_output_remain_unchanged() -> None:
    material_names = (
        "set_freq set_split_freq set_mode set_split_mode set_ptt set_vfo "
        "set_level set_func set_split_vfo send_raw"
    ).split()
    material_defs = {
        definition
        for definition in COMMAND_TABLE.values()
        if definition.is_set or definition.long == "send_raw"
    }
    assert {definition.long for definition in material_defs} == set(material_names)
    assert {
        key for key, definition in COMMAND_TABLE.items() if definition in material_defs
    } == {
        alias
        for definition in material_defs
        for alias in (definition.short, definition.long)
    }
    for wire in (b"F 1", b"\\set_freq 1", b"T 0", b"\\set_ptt 0"):
        assert (
            format_response(parse_line(wire), RigctldResponse(), ClientSession())
            == b"RPRT 0\n"
        )


def test_non_writes_and_future_material_intents_fail_closed() -> None:
    non_writes = {
        definition.long
        for definition in COMMAND_TABLE.values()
        if not definition.is_set
        and definition.long != "send_raw"
        and definition.long == definition.long.lower()
    }
    for name in (*non_writes, "future_write"):
        with pytest.raises(ValueError, match="unmapped rigctld TX policy intent"):
            _classify_rigctld_tx_intent(_intent(name))

    for name, key in (("set_level", "future"), ("set_func", "future")):
        with pytest.raises(ValueError, match="unmapped rigctld TX policy intent"):
            _classify_rigctld_tx_intent(
                _intent(name, level=key, func=key, value=1, on=True)
            )


_BLOCK_WIRES = (
    b"T 1",
    b"U TUNER 1",
    b"w FE FE 98 E0 03 FD",
    b"w FE FE 98 E0 28 00 01 FD",
)


def _store(case: str) -> tuple[StateStore, object | None]:
    clock = FreshnessClock(start=10.0)
    store = StateStore(freshness_clock=clock)
    if case == "absent":
        return store, None
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=1 if case == "value" else case == "tx",
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic={"timestamp": float("nan"), "future": 11.0}.get(
                case, 9.0
            ),
            max_age={"before": 1.1, "exact": 1.0, "after": 0.9}.get(
                case, float("inf") if case == "max-age" else 2.0
            ),
        )
    )
    if case == "stale":
        clock.advance(2.1)
    snapshot = store.snapshot()
    if case == "generation":
        field = replace(snapshot.fields[0], provider_generation=1)
        snapshot = replace(snapshot, fields=(field,))
        return store, snapshot
    return store, None


def _handler(store: StateStore, *, public_store: bool = True):
    radio = AsyncMock()
    radio.capabilities = {CAP_RIT}
    if public_store:
        radio.state_store = store
    else:
        del radio.state_store
    routing = Mock()
    routing.set_func = AsyncMock(return_value=RigctldResponse())
    routing.set_level = AsyncMock(return_value=RigctldResponse())
    radio.rigctld_routing = Mock(return_value=routing)
    radio._send_civ_raw = AsyncMock(return_value=None)
    radio.get_data_mode = AsyncMock(return_value=False)
    return RigctldHandler(radio, RigctldConfig(), state_store=store), radio, routing


def _attempt(radio: AsyncMock, routing: Mock, wire: bytes) -> AsyncMock:
    if wire.startswith(b"T"):
        return radio.set_ptt
    if wire.startswith(b"U"):
        return routing.set_func
    return radio._send_civ_raw


# Every BLOCK wire is refused on a positive TX reading. On a missing or stale
# reading every BLOCK wire but ``T 1`` is refused too: the key is the one
# exception (MOR-1810, ``test_ptt_on_is_sent_without_a_usable_rf_reading``).
_HARD_BLOCK_REFUSAL_ROWS = tuple(
    (case, wire)
    for case in ("tx", "absent", "stale", "generation")
    for wire in _BLOCK_WIRES
    if case == "tx" or wire != b"T 1"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "wire"), _HARD_BLOCK_REFUSAL_ROWS)
@pytest.mark.parametrize(
    "public_store", [True, False], ids=["radio-store", "server-store"]
)
async def test_hard_blocks_require_fresh_known_rx(
    case: str, wire: bytes, public_store: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, forced = _store(case)
    handler, radio, routing = _handler(store, public_store=public_store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)
    command = parse_line(wire)
    response = await handler.execute(command)
    assert response.error is HamlibError.ERJCTED
    assert format_response(command, response, ClientSession()) == b"RPRT -9\n"
    _attempt(radio, routing, wire).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", _BLOCK_WIRES)
async def test_hard_blocks_dispatch_once_with_fresh_rx(wire: bytes) -> None:
    handler, radio, routing = _handler(_store("rx")[0])
    response = await handler.execute(parse_line(wire))
    assert response.ok
    _attempt(radio, routing, wire).assert_awaited_once()
    if wire.startswith(b"w"):
        radio._send_civ_raw.assert_awaited_once_with(
            bytes.fromhex(wire[2:].decode("ascii").replace(" ", ""))
        )


# ── MOR-1810: a key is not blocked by a missing or stale PTT/RF reading ─────
# Owner rule: transmit is not blocked by missing confirmation. On the
# standalone server the ``tx_state.ptt`` observation is periodically missing
# or stale, and ``T 1`` was refused with a bare ``RPRT -9`` inside every
# not-fresh window, so a logger lost a transmit slot with nothing wrong. The
# key now goes out and the missing reading is logged. The refusal that rests
# on a positive reading -- the radio is known to be transmitting -- stays, and
# so does the fail-closed refusal of every other BLOCK family (rows above).


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["absent", "stale", "generation"])
@pytest.mark.parametrize(
    "public_store", [True, False], ids=["radio-store", "server-store"]
)
async def test_ptt_on_is_sent_without_a_usable_rf_reading(
    case: str,
    public_store: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, forced = _store(case)
    handler, radio, _routing = _handler(store, public_store=public_store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)
    caplog.set_level(logging.WARNING, logger="rigplane.rigctld.handler")
    command = parse_line(b"T 1")
    try:
        response = await handler.execute(command)
    finally:
        # A key that reached the rig armed the key-down bound; retire it.
        handler.stop_key_down_backstop()

    assert response.ok
    assert format_response(command, response, ClientSession()) == b"RPRT 0\n"
    radio.set_ptt.assert_awaited_once_with(True)
    readings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "missing or stale" in record.getMessage()
    ]
    assert len(readings) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "public_store", [True, False], ids=["radio-store", "server-store"]
)
async def test_ptt_on_is_still_refused_while_the_radio_is_known_to_transmit(
    public_store: bool,
) -> None:
    """A positive reading still refuses: what MOR-1810 removed rested only on a
    missing or stale one."""
    handler, radio, _routing = _handler(_store("tx")[0], public_store=public_store)
    command = parse_line(b"T 1")

    response = await handler.execute(command)

    assert response.error is HamlibError.ERJCTED
    assert format_response(command, response, ClientSession()) == b"RPRT -9\n"
    radio.set_ptt.assert_not_awaited()


# ── MOR-3378: an unmanaged raw de-key must never be refused ─────────────────
# The unmanaged branch of ``_RigctldCommandExecutor.execute`` maps every
# ``w`` frame to the BLOCK family, so a raw PTT off (``1C 00 00``) or tuner
# off (``1C 01 00``) was refused once the observed PTT read TX or went
# stale — leaving a raw keyer keyed. An exact de-key frame is exempt from
# that RF-state refusal on this seat, exactly as the typed ``T 0`` always
# was (``PttOff`` is ALWAYS_PASS) and as the unmanaged HTTP raw seat
# already exempts it (PR #4122).

_DEKEY_WIRES = (
    (b"w FE FE 98 E0 1C 00 00 FD", b"\xfe\xfe\x98\xe0\x1c\x00\x00\xfd"),
    (b"w FE FE 98 E0 29 00 1C 00 00 FD", b"\xfe\xfe\x98\xe0\x29\x00\x1c\x00\x00\xfd"),
    (b"w FE FE 98 E0 1C 01 00 FD", b"\xfe\xfe\x98\xe0\x1c\x01\x00\xfd"),
    (b"w FE FE 98 E0 28 00 00 FD", b"\xfe\xfe\x98\xe0\x28\x00\x00\xfd"),
    (b"w FE FE 98 E0 29 00 28 00 00 FD", b"\xfe\xfe\x98\xe0\x29\x00\x28\x00\x00\xfd"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tx", "absent"], ids=["tx", "unknown"])
@pytest.mark.parametrize(
    ("wire", "frame"),
    _DEKEY_WIRES,
    ids=[
        "ptt-off",
        "cmd29-ptt-off",
        "tuner-off",
        "voice-memory-stop",
        "cmd29-voice-memory-stop",
    ],
)
async def test_unmanaged_raw_dekey_passes_rf_state_refusal(
    case: str, wire: bytes, frame: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, forced = _store(case)
    handler, radio, _routing = _handler(store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)

    response = await handler.execute(parse_line(wire))

    assert response.ok, (
        "MOR-3378: an exact raw de-key must not be refused by the RF-state check"
    )
    radio._send_civ_raw.assert_awaited_once_with(frame)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wire",
    (
        b"w FE FE 98 E0 1C 00 01 FD",
        b"w FE FE 98 E0 1C 00 00 00 FD",
        b"w FE FE 98 E0 03 FD",
        b"w FE FE 98 E0 29 00 28 00 01 FD",
        b"w FE FE 98 E0 28 00 00 00 FD",
    ),
    ids=[
        "raw-ptt-on",
        "dekey-with-extra-byte",
        "non-tx-raw",
        "cmd29-voice-memory-tx",
        "voice-stop-with-extra-byte",
    ],
)
async def test_unmanaged_non_dekey_raw_still_refused_while_tx(wire: bytes) -> None:
    handler, radio, _routing = _handler(_store("tx")[0])

    response = await handler.execute(parse_line(wire))

    assert response.error is HamlibError.ERJCTED
    radio._send_civ_raw.assert_not_awaited()


@pytest.mark.parametrize(
    ("case", "expected"),
    [("before", tx_interlock.RfState.RX)]
    + [
        (case, tx_interlock.RfState.UNKNOWN)
        for case in ("exact", "after", "future", "timestamp", "max-age", "generation")
    ],
)
def test_rf_truth_enforces_strict_age_and_shape(
    case: str, expected: tx_interlock.RfState, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, forced = _store(case)
    handler, _, _ = _handler(store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)
    assert handler._resolve_rigctld_rf_state() is expected  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tx", "rx", "absent", "stale", "generation"])
async def test_structural_exemptions_never_resolve_rf_truth(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-1881: only the genuinely structural exemptions skip RF truth.

    Before MOR-1881, this test (under its old name,
    ``test_non_block_dispositions_never_resolve_rf_truth``) asserted that
    *every* non-BLOCK disposition — including DEFER — never inspected RF
    truth and always dispatched immediately. That was the MOR-1629
    acceptance gap made concrete: DEFER-classified writes (freq/mode/vfo/
    split/RIT/XIT) executed unconditionally during known TX, because the
    rigctld seat never consumed the shared deferred-TX lane. DEFER writes
    now correctly consult RF truth (see the ``test_defer_*`` cases below);
    only the hard safety-barrier ALWAYS_PASS writes (PTT off, tuner off)
    and the untouched TX_SAFE level writes remain exempt, which this test
    now checks specifically. An unkey must never be blocked, deferred, or
    delayed by the TX interlock.
    """
    handler, radio, routing = _handler(_store(case)[0])
    resolver = Mock(side_effect=AssertionError("RF truth inspected"))
    monkeypatch.setattr(handler, "_resolve_rigctld_rf_state", resolver)
    for wire in (b"T 0", b"U TUNER 0", b"L AF 0.5"):
        assert (await handler.execute(parse_line(wire))).ok
    resolver.assert_not_called()
    radio.set_ptt.assert_awaited_once_with(False)
    routing.set_func.assert_awaited_once_with("TUNER", False, vfo=None)


# ── MOR-1881 (owner ruling 2026-08-17, superseding the deferred-TX-lane ─────
# design in PR #2755): DEFER-classified writes are silently dropped (RPRT 0,
# radio untouched) during known TX, and truthfully refused under UNKNOWN/
# stale RF -- never held in-band. See ``RigctldHandler._defer_write_gate``.
# The parametrized rows below cover the two remaining DEFER wire families
# (``S`` → ``set_split_vfo``, ``U SPLIT`` → ``set_func`` SPLIT); each row
# asserts on the call path its own wire command takes (MOR-1893). Freq/mode/
# VFO/RIT/XIT are no longer DEFER (MOR-1940, MOR-2171) and are pinned by
# ``test_authority_approved_writes_dispatch_in_every_rf_state`` and
# ``test_rit_xit_now_dispatch_in_every_rf_state`` instead.


_DEFER_WIRES = (b"S 1 VFOA", b"U SPLIT 1")


def _defer_wire_mocks(
    radio: AsyncMock, routing: Mock, wire: bytes
) -> tuple[AsyncMock, ...]:
    """Return the mocks on the call path ``wire`` actually takes (MOR-1893).

    ``S`` (set_split_vfo) calls ``radio.set_split`` directly from
    ``_execute_set_split_vfo``. ``U SPLIT`` instead goes through the routing
    layer (``_execute_set_func`` → ``self._routing.set_func``, the
    ``routing`` mock here) and never reaches ``radio.set_split`` directly —
    watching only ``radio.set_split`` for it asserted nothing: that row
    stayed green even with the drop gate fully disabled.
    """
    if wire.startswith(b"U"):
        return (routing.set_func, radio.set_split)
    return (radio.set_split,)


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", _DEFER_WIRES)
async def test_defer_writes_in_known_rx_dispatch_immediately(wire: bytes) -> None:
    # Not asserting the specific underlying radio call here: which method
    # set_vfo/set_func(SPLIT) route to depends on profile/receiver routing
    # this generic mock radio doesn't model. The contrast that matters (the
    # write reaches the radio in RX but never does in TX) is asserted by
    # test_defer_writes_are_dropped_silently_during_known_tx below.
    handler, _radio, _routing = _handler(_store("rx")[0])
    response = await handler.execute(parse_line(wire))
    assert response.ok


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["absent", "stale", "generation"])
@pytest.mark.parametrize("wire", _DEFER_WIRES)
async def test_defer_writes_fail_closed_on_unknown_rf_state(
    wire: bytes, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, forced = _store(case)
    handler, radio, routing = _handler(store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)
    response = await handler.execute(parse_line(wire))
    assert response.error is HamlibError.ERJCTED
    for untouched in _defer_wire_mocks(radio, routing, wire):
        untouched.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("wire", _DEFER_WIRES)
async def test_defer_writes_are_dropped_silently_during_known_tx(
    wire: bytes,
) -> None:
    """The owner-ruled outcome (MOR-1881): during known TX, a DEFER write is
    not sent to the radio at all -- it is dropped and answered ``RPRT 0``,
    mirroring hamlib's own core (``rig_set_mode`` / ``rig_set_split_vfo`` /
    ``rig_set_split_mode`` / the ``set_freq`` RX-VFO skip in hamlib's
    ``src/rig.c``), which is written that way to avoid WSJT-X treating a
    non-zero RPRT mid-sequence as a hard rig-control failure.
    """
    handler, radio, routing = _handler(_store("tx")[0])
    response = await handler.execute(parse_line(wire))
    assert response.ok
    assert format_response(parse_line(wire), response, ClientSession()) == b"RPRT 0\n"
    for untouched in _defer_wire_mocks(radio, routing, wire):
        untouched.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tx", "absent", "stale", "generation"])
@pytest.mark.parametrize(
    ("wire", "method", "expected_args"),
    (
        (b"F 14074000", "set_freq", (14_074_000,)),
        (b"M USB 2400", "set_mode", ("USB",)),
        (b"V VFOA", None, ()),
    ),
)
async def test_authority_approved_writes_dispatch_in_every_rf_state(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
    wire: bytes,
    method: str | None,
    expected_args: tuple[object, ...],
) -> None:
    store, forced = _store(case)
    handler, radio, _routing = _handler(store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)

    response = await handler.execute(parse_line(wire))

    assert response.ok
    if method is not None:
        called = getattr(radio, method)
        called.assert_awaited_once()
        assert called.await_args.args == expected_args
    assert handler._command_service.lifecycle_events()[-1].state == "acknowledged"  # noqa: SLF001


@pytest.mark.asyncio
async def test_plain_ssb_write_with_data_still_enabled_is_not_reported_success() -> (
    None
):
    """Negative readback control for the ``M USB 2400`` rows above.

    The concrete ``get_data_mode`` readback in ``_handler`` is load-bearing:
    it models a radio that truthfully reports DATA cleared after
    ``set_data_mode(False)`` (contract: ``get_data_mode() -> bool``). A radio
    whose readback still reports DATA active must not be answered ``RPRT 0``.
    """
    handler, radio, _routing = _handler(_store("rx")[0])
    radio.get_data_mode = AsyncMock(return_value=True)

    response = await handler.execute(parse_line(b"M USB 2400"))

    assert response.error is HamlibError.ENAVAIL
    radio.set_mode.assert_awaited_once()
    radio.set_data_mode.assert_awaited_once_with(False)


@pytest.mark.asyncio
async def test_dropped_write_leaves_state_store_and_lifecycle_untouched() -> None:
    """The single most important test in this file (MOR-1881 AC2).

    A dropped write must be invisible to our own state model: no pending
    overlay, no lifecycle event of any kind, no observation -- nothing that
    could make our own UI show a value the radio never took. This is what
    "refuse above CommandService.execute" (rather than inside the injected
    executor) buys: ``_record_intent_overlay`` and the "accepted"/"queued"
    lifecycle events run INSIDE ``execute``, so a write that never reaches
    ``execute`` cannot produce any of them.

    Split remains DEFER, so it continues to pin the drop's shape while
    band/frequency, mode, and pure VFO commands bypass observed RF state.
    """
    store = _store("tx")[0]
    handler, radio, _routing = _handler(store)

    response = await handler.execute(parse_line(b"S 1 VFOA"))

    assert response.ok
    radio.set_split.assert_not_awaited()
    assert handler._command_service.lifecycle_events() == ()  # noqa: SLF001
    assert (
        handler._command_service.pending_overlays(  # noqa: SLF001
            source="rigctld", session_id=None
        )
        == ()
    )
    with pytest.raises(KeyError):
        store.snapshot().field("global.tx_state.split")


@pytest.mark.asyncio
async def test_known_tx_drop_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="rigplane.rigctld.handler")
    handler, _radio, _routing = _handler(_store("tx")[0])

    response = await handler.execute(parse_line(b"S 1 VFOA"))

    assert response.ok
    drop_records = [r for r in caplog.records if "dropped" in r.getMessage()]
    assert len(drop_records) == 1
    assert drop_records[0].levelno == logging.WARNING
    message = drop_records[0].getMessage()
    assert "set_split_vfo" in message
    assert "transmitting" in message


# ── RIT/XIT have no wire-level command definition at all (COMMAND_TABLE has
# no "set_rit" / "set_xit" / "get_xit" entry -- a pre-existing gap, not
# introduced here), so these tests build a RigctldCommand directly rather
# than going through parse_line. They still go through handler.execute(),
# which dispatches to _cmd_set_rit / _cmd_set_xit and therefore through
# _defer_write_gate exactly as the wire-reachable commands above do --
# unlike the previous version of these tests, which called
# CommandService.execute() directly and so bypassed the gate entirely.


def _rit_xit_cmd(name: str, hz: int) -> RigctldCommand:
    return RigctldCommand(short_cmd=name, long_cmd=name, args=(str(hz),), is_set=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["set_rit", "set_xit"])
async def test_rit_xit_dispatch_immediately_in_known_rx(name: str) -> None:
    handler, radio, _routing = _handler(_store("rx")[0])
    response = await handler.execute(_rit_xit_cmd(name, 1))
    assert response.ok
    radio.set_rit_frequency.assert_awaited_once_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tx", "absent", "stale", "generation"])
@pytest.mark.parametrize("name", ["set_rit", "set_xit"])
async def test_rit_xit_now_dispatch_in_every_rf_state(
    name: str, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-1940: RIT/XIT moved DEFER -> tx-safe (bench item B3, closed:
    accepted and applied during transmit, confirmed by read-back). This
    replaces test_rit_xit_fail_closed_on_unknown_rf_state and
    test_rit_xit_are_dropped_silently_during_known_tx, which pinned the
    opposite (now-superseded) behaviour.
    """
    store, forced = _store(case)
    handler, radio, _routing = _handler(store)
    if forced is not None:
        monkeypatch.setattr(StateStore, "snapshot", lambda _: forced)

    response = await handler.execute(_rit_xit_cmd(name, 1))

    assert response.ok
    radio.set_rit_frequency.assert_awaited_once_with(1)


# ── MOR-1882: the two-sided rule for answering a write with ``RPRT 0`` ─────
# Success may be claimed for a write the radio never saw in exactly one case:
# the deliberate pre-send policy drop above (known TX, MOR-1881), which is
# bounded because it ends when the operator unkeys, and which is taken before
# the command service is ever entered -- so it leaves no lifecycle record at
# all. Every other way a write can fail to land (timeout, in-flight
# invalidation, any terminal lifecycle state that is not evidence the write
# was applied) is reported truthfully. Without both halves pinned the
# carve-out widens into a loophole that swallows real failures.


class _TerminalStateService:
    """Real command service with one extra terminal lifecycle event appended.

    Models an executor seam that reports a non-applied terminal outcome by
    returning it rather than by raising -- the case the handler used to
    answer ``RPRT 0`` because it discarded the result entirely.

    ``command_id=None`` attributes the extra event to a *different* command,
    which is what makes the id filter in ``_terminal_lifecycle_state``
    testable: the returned event slice is a window on a shared log, so a
    concurrent command's terminal event can be the last one in it.
    """

    def __init__(self, inner: object, state: str, command_id: str | None) -> None:
        self._inner = inner
        self._state = state
        self._command_id = command_id

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    async def execute(
        self, intent: CommandIntent, *, executor: CommandExecutor | None = None
    ) -> CommandServiceResult:
        result = await self._inner.execute(  # type: ignore[attr-defined]
            intent, executor=executor
        )
        return replace(
            result,
            lifecycle_events=result.lifecycle_events
            + (
                CommandLifecycleEvent(
                    command_id=intent.id
                    if self._command_id is None
                    else self._command_id,
                    state=self._state,  # type: ignore[arg-type]
                    timestamp_monotonic=0.0,
                    source="rigctld",
                ),
            ),
        )


@pytest.mark.asyncio
async def test_applied_write_still_answers_rprt_0() -> None:
    """Positive control: an ordinary write is unaffected by the new checks."""
    handler, radio, _routing = _handler(_store("rx")[0])

    response = await handler.execute(parse_line(b"F 14074000"))

    assert response.ok
    radio.set_freq.assert_awaited_once()
    states = [e.state for e in handler._command_service.lifecycle_events()]  # noqa: SLF001
    assert states[-1] == "acknowledged"


@pytest.mark.asyncio
async def test_write_timeout_answers_etimeout_not_rprt_0() -> None:
    handler, radio, _routing = _handler(_store("rx")[0])
    radio.set_freq = AsyncMock(side_effect=RigplaneTimeoutError("no CI-V reply"))

    response = await handler.execute(parse_line(b"F 14074000"))

    assert response.error is HamlibError.ETIMEOUT
    states = [e.state for e in handler._command_service.lifecycle_events()]  # noqa: SLF001
    assert states[-1] == "timed_out"


@pytest.mark.asyncio
async def test_write_invalidated_in_flight_is_neither_success_nor_einternal() -> None:
    """Supersession/invalidation is a real terminal outcome, not an internal bug.

    The write completed at the backend but was no longer the live command when
    it did, so nothing may be claimed about the radio's state.
    """
    handler, radio, _routing = _handler(_store("rx")[0])

    async def _invalidate(*_args: object, **_kwargs: object) -> None:
        service = handler._command_service  # noqa: SLF001
        sent = [e for e in service.lifecycle_events() if e.state == "sent"]
        service.fail_command(sent[-1].command_id, source="rigctld", session_id=None)

    radio.set_freq = AsyncMock(side_effect=_invalidate)

    response = await handler.execute(parse_line(b"F 14074000"))

    assert response.error is HamlibError.ERJCTED
    assert response.error is not HamlibError.EINTERNAL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("failed", HamlibError.ERJCTED),
        ("timed_out", HamlibError.ETIMEOUT),
        ("superseded", HamlibError.ERJCTED),
    ],
)
async def test_unapplied_terminal_state_is_never_answered_with_rprt_0(
    state: str, expected: HamlibError
) -> None:
    handler, _radio, _routing = _handler(_store("rx")[0])
    handler._command_service = _TerminalStateService(  # type: ignore[assignment]  # noqa: SLF001
        handler._command_service,  # noqa: SLF001
        state,
        None,
    )

    response = await handler.execute(parse_line(b"F 14074000"))

    assert response.error is expected


@pytest.mark.asyncio
async def test_another_commands_terminal_state_does_not_fail_this_write() -> None:
    """Truthfulness is per command, not per event log.

    ``CommandServiceResult.lifecycle_events`` is a window on a shared log, so
    a concurrent command's terminal event can be the last entry in it. Reading
    the log without matching the command id would fail an unrelated healthy
    write -- and, on the other side of the same bug, let a foreign
    ``acknowledged`` vouch for a write that never landed.
    """
    handler, radio, _routing = _handler(_store("rx")[0])
    handler._command_service = _TerminalStateService(  # type: ignore[assignment]  # noqa: SLF001
        handler._command_service,  # noqa: SLF001
        "failed",
        "rigctld-set-freq-someone-elses-command",
    )

    response = await handler.execute(parse_line(b"F 14074000"))

    assert response.ok
    radio.set_freq.assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_write_timeout_answers_etimeout_not_empty_success() -> None:
    """``w`` used to swallow its own timeout and answer ``RPRT 0`` with no data."""
    handler, radio, _routing = _handler(_store("rx")[0])
    radio._send_civ_raw = AsyncMock(side_effect=RigplaneTimeoutError("no reply"))

    response = await handler.execute(parse_line(b"w FE FE 98 E0 03 FD"))

    assert response.error is HamlibError.ETIMEOUT
    assert response.values == []
    states = [e.state for e in handler._command_service.lifecycle_events()]  # noqa: SLF001
    assert states[-1] == "timed_out"


@pytest.mark.asyncio
async def test_success_without_a_lifecycle_record_is_only_the_tx_drop() -> None:
    """The narrow half, stated as a property rather than as a single case.

    A write answered ``RPRT 0`` either never entered the command service at
    all -- the known-TX policy drop, the one success this seat may report for
    a write the radio never saw -- or ended in an applied terminal state.

    The property is about *shape*, not about the drop being the only
    deliberate silence: :meth:`RigctldHandler._route_ptt` also answers
    ``RPRT 0`` for a policy-declined unkey without writing, and it satisfies
    this property from the other side, because that decision is taken inside
    the executor and does leave an ``acknowledged`` record.

    The dropped half uses split, which remains DEFER. The applied half keeps
    frequency, an authority-approved family that no longer consults RF state.
    """
    dropped_handler, dropped_radio, _ = _handler(_store("tx")[0])
    dropped = await dropped_handler.execute(parse_line(b"S 1 VFOA"))
    assert dropped.ok
    dropped_radio.set_split.assert_not_awaited()
    assert dropped_handler._command_service.lifecycle_events() == ()  # noqa: SLF001

    applied_handler, applied_radio, _ = _handler(_store("rx")[0])
    applied = await applied_handler.execute(parse_line(b"F 14074000"))
    assert applied.ok
    applied_radio.set_freq.assert_awaited_once()
    states = [
        e.state
        for e in applied_handler._command_service.lifecycle_events()  # noqa: SLF001
    ]
    assert states[-1] == "acknowledged"


# ── MOR-1892: the seat's own unkey must not blind its RF truth ─────────────
# The interlock reads the OBSERVED PTT field, and after a client's unkey that
# observation still reads "transmitting" until the next poll. WSJT-X in
# "Fake It" split restores the dial a fixed 100 ms after its unkey
# (``QThread::msleep(100)`` in its own
# ``TransceiverBase::set``), squarely inside that window, so the restore is
# dropped and the rig is left on the transmit-shifted frequency.
#
# The seat closes it by asking the radio, not by inferring RX from its own
# successful write — see ``CommandService._request_write_confirmation``.


class _RecordingStateModelService:
    def __init__(self) -> None:
        self.requests: list[tuple[tuple[FieldPath, ...], str, float]] = []

    def ensure_fresh(
        self,
        paths: object,
        *,
        max_age: float,
        priority: object,
        reason: str,
        timeout: float | None = None,
        require_fresh_dispatch: bool = False,
    ) -> None:
        self.requests.append((tuple(paths), str(priority), max_age))  # type: ignore[arg-type]
        return None


def _handler_with_freshness(store: StateStore):
    radio = AsyncMock()
    radio.capabilities = {CAP_RIT}
    radio.state_store = store
    routing = Mock()
    routing.set_func = AsyncMock(return_value=RigctldResponse())
    routing.set_level = AsyncMock(return_value=RigctldResponse())
    radio.rigctld_routing = Mock(return_value=routing)
    radio._send_civ_raw = AsyncMock(return_value=None)
    freshness = _RecordingStateModelService()
    handler = RigctldHandler(
        radio,
        RigctldConfig(),
        state_store=store,
        state_model_service=freshness,  # type: ignore[arg-type]
    )
    return handler, radio, freshness


_PTT_PATH = FieldPath.global_("tx_state", "ptt")


@pytest.mark.asyncio
async def test_unkey_asks_the_radio_to_re_observe_rf_truth() -> None:
    handler, radio, freshness = _handler_with_freshness(_store("tx")[0])

    response = await handler.execute(parse_line(b"T 0"))

    assert response.ok
    radio.set_ptt.assert_awaited_once_with(False)
    ptt_requests = [item for item in freshness.requests if item[0] == (_PTT_PATH,)]
    assert len(ptt_requests) == 1
    _paths, priority, max_age = ptt_requests[0]
    assert priority == "command"
    # Not "recent enough" — strictly newer than the write. Any positive age
    # would be satisfied by the pre-unkey observation that reads TX.
    assert 0 < max_age < 1e-6


@pytest.mark.asyncio
async def test_dropped_write_asks_for_nothing() -> None:
    """A write that never reached the radio changed no field to re-observe."""
    handler, radio, freshness = _handler_with_freshness(_store("tx")[0])

    response = await handler.execute(parse_line(b"S 1 VFOA"))

    assert response.ok
    radio.set_split.assert_not_awaited()
    assert freshness.requests == []


# ---------------------------------------------------------------------------
# MOR-1900: a ``t`` poll must not manufacture canonical RF truth
# ---------------------------------------------------------------------------


def _mirror_handler(store: StateStore, *, ptt: bool = False):
    """Handler whose legacy mirror answers ``t`` when the projection misses.

    ``RadioState.ptt`` defaults to ``False`` with no age bound, so this is
    exactly the never-observed mirror that used to be laundered into the
    canonical store as a fresh radio observation.
    """
    radio = AsyncMock()
    radio.capabilities = {CAP_RIT}
    radio.state_store = store
    radio._state_diagnostics = StateDiagnosticsRecorder(enabled=True)
    state = RadioState()
    state.ptt = ptt
    radio.radio_state = state
    routing = Mock()
    routing.set_func = AsyncMock(return_value=RigctldResponse())
    routing.set_level = AsyncMock(return_value=RigctldResponse())
    radio.rigctld_routing = Mock(return_value=routing)
    radio._send_civ_raw = AsyncMock(return_value=None)
    return RigctldHandler(radio, RigctldConfig(), state_store=store), radio


@pytest.mark.asyncio
async def test_ptt_poll_leaves_an_absent_canonical_field_absent() -> None:
    store = StateStore()
    handler, _radio = _mirror_handler(store)

    response = await handler.execute(parse_line(b"t"))

    # The client is still answered from the mirror — unchanged wire behaviour.
    assert response.ok
    assert response.values == ["0"]
    # ... but nothing was published as canonical truth.
    with pytest.raises(KeyError):
        store.snapshot().field(_PTT_PATH)


def _stale_ptt_store(clock: VirtualClock) -> StateStore:
    """Store whose canonical PTT field has actually decayed to STALE.

    ``mark_stale_due`` is the store's sole freshness-decay entry point, so a
    field only stops projecting once it has been driven through it. Every
    timestamp comes from the shared virtual clock: the observation is stamped
    at the clock's now, the clock advances past the 1 s ``max_age``, and the
    decay is driven with that same virtual now -- nothing reads the real
    clock.
    """
    store = StateStore(freshness_clock=FreshnessClock(start=clock()))
    store.apply(
        Observation(
            path=_PTT_PATH,
            value=False,
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic=clock(),
            max_age=1.0,
        )
    )
    clock.advance(5.0)
    store.mark_stale_due(now=clock())
    return store


@pytest.mark.asyncio
async def test_ptt_poll_leaves_a_stale_canonical_field_untouched(
    virtual_clock: VirtualClock,
) -> None:
    store = _stale_ptt_store(virtual_clock)
    handler, _radio = _mirror_handler(store)
    before = store.snapshot().field(_PTT_PATH)
    assert before.freshness is not FreshnessState.FRESH

    response = await handler.execute(parse_line(b"t"))

    assert response.ok
    assert response.values == ["0"]
    after = store.snapshot().field(_PTT_PATH)
    assert after.source.source == "test"
    assert after.freshness is before.freshness
    assert after.last_observed_monotonic == before.last_observed_monotonic
    # A stale field is not evidence of RX, and the poll did not make it one.
    assert handler._resolve_rigctld_rf_state() is tx_interlock.RfState.UNKNOWN


@pytest.mark.asyncio
async def test_ptt_poll_does_not_unlock_a_deferred_write() -> None:
    """Refusal replaces fabrication: a poll cannot create RX truth.

    Split remains DEFER and therefore probes that the poll cannot fabricate
    RX truth.
    """
    store = StateStore()
    handler, radio = _mirror_handler(store)

    poll = await handler.execute(parse_line(b"t"))
    assert poll.values == ["0"]

    assert handler._resolve_rigctld_rf_state() is tx_interlock.RfState.UNKNOWN

    command = parse_line(b"S 1 VFOA")
    response = await handler.execute(command)

    assert response.error is HamlibError.ERJCTED
    assert format_response(command, response, ClientSession()) == b"RPRT -9\n"
    radio.set_split.assert_not_awaited()


@pytest.mark.asyncio
async def test_ptt_poll_records_the_mirror_fallback_as_a_diagnostic() -> None:
    """A silent miss must not read as coverage."""
    store = StateStore()
    handler, radio = _mirror_handler(store, ptt=True)

    await handler.execute(parse_line(b"t"))

    events = [
        event
        for event in radio._state_diagnostics.events()
        if event.kind == "rigctld_ptt_mirror_fallback"
    ]
    assert len(events) == 1
    assert events[0].source == "rigctld.handler"
    assert events[0].details["value"] is True


def _rf_snapshot_base() -> tuple[FreshnessClock, StateStore]:
    """One fresh PTT=False observation at t0=10.0 on a manual clock."""

    clock = FreshnessClock(start=10.0)
    store = StateStore(freshness_clock=clock)
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=clock.now(),
            max_age=1.0,
        )
    )
    return clock, store


def _corrupt_rf_snapshot(snapshot: StateSnapshot, case: str) -> StateSnapshot:
    path = FieldPath.global_("tx_state", "ptt")
    field = snapshot.field(path)
    if case == "missing":
        return replace(snapshot, fields=())
    if case == "stale-flag":
        stale = replace(field, freshness=FreshnessState.STALE)
        return replace(snapshot, fields=(stale,))
    if case == "non-bool":
        return replace(snapshot, fields=(replace(field, value=1),))
    if case == "max-age-none":
        return replace(snapshot, fields=(replace(field, max_age=None),))
    if case == "max-age-zero":
        return replace(snapshot, fields=(replace(field, max_age=0.0),))
    if case == "nan-observed":
        nan = replace(field, last_observed_monotonic=float("nan"))
        return replace(snapshot, fields=(nan,))
    if case == "inf-max-age":
        return replace(snapshot, fields=(replace(field, max_age=float("inf")),))
    if case == "nan-generated":
        return replace(snapshot, generated_at_monotonic=float("nan"))
    if case == "generation-mismatch":
        moved = replace(field, provider_generation=field.provider_generation + 1)
        return replace(snapshot, fields=(moved,))
    if case == "negative-generation":
        negative = replace(field, provider_generation=-1)
        return replace(snapshot, fields=(negative,), provider_generation=-1)
    raise AssertionError(f"unknown corruption case: {case}")


_RIGCTLD_CORRUPT_CASES = (
    "missing",
    "stale-flag",
    "non-bool",
    "max-age-none",
    "max-age-zero",
    "nan-observed",
    "inf-max-age",
    "nan-generated",
    "age-at-ttl",
    "age-over-ttl",
    "future",
    "generation-mismatch",
    "negative-generation",
)


@pytest.mark.parametrize("case", _RIGCTLD_CORRUPT_CASES)
def test_rigctld_resolver_matches_shared_resolver_on_corrupt_shapes(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rigctld seat and the shared resolver refuse every corrupt shape.

    The negative-generation row is the delegation contract: the seat
    refuses it today, and the shared resolver must refuse it too before
    the seat can delegate.
    """

    clock, store = _rf_snapshot_base()
    if case == "age-at-ttl":
        clock.advance(1.0)
        snapshot = store.snapshot()
    elif case == "age-over-ttl":
        clock.advance(1.5)
        snapshot = store.snapshot()
    elif case == "future":
        _observe_future_ptt(store, clock)
        snapshot = store.snapshot()
    else:
        snapshot = _corrupt_rf_snapshot(store.snapshot(), case)
    handler, _, _ = _handler(store)
    monkeypatch.setattr(StateStore, "snapshot", lambda _: snapshot)
    assert handler._resolve_rigctld_rf_state() is tx_interlock.RfState.UNKNOWN  # noqa: SLF001
    assert tx_interlock.resolve_rf_state(snapshot) is tx_interlock.RfState.UNKNOWN


def _observe_future_ptt(store: StateStore, clock: FreshnessClock) -> None:
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=clock.now() + 5.0,
            max_age=1.0,
        )
    )
