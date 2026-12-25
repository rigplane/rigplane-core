"""C3 RED: adapter TX path (MOR-3821, spec 7.2/7.3/7.4/5.7/6.4)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.profiles import get_radio_profile
from rigplane.runtime.managed_tx_authority import ManagedTxAuthority
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.runtime.managed_tx_state import ManagedTxIntentKind
from rigplane.testing.timing import VirtualClock, await_until
from test_managed_tx_authority import FakeConfigStore, FakeLane

from tci_adapter_stub import (
    StubAuthority,
    StubCommandQueue,
    StubCommandService,
    StubIcomRadio,
    StubProfile,
    build_store,
    make_handler,
    observe,
)


def _loaded_store():  # type: ignore[no-untyped-def]
    return build_store(
        {
            FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("main", "freq_mode", "data_mode"): 0,
            FieldPath.global_("tx_state", "split"): False,
            FieldPath.global_("operator_controls", "rit_freq"): 0,
            FieldPath.global_("tx_state", "rit_on"): False,
            FieldPath.global_("tx_state", "rit_tx"): False,
            FieldPath.global_("operator_controls", "power_level"): 0.5,
        }
    )


def _data2_radio():  # type: ignore[no-untyped-def]
    profile = StubProfile(modes=("AM", "LSB", "USB", "CW", "FM"), data_mode_count=3)
    radio = StubIcomRadio(profile=profile)
    radio.mod_inputs = {2: 5}
    return radio


def _seam(radio=None, store=None, **kwargs):  # type: ignore[no-untyped-def]
    """Real ManagedTxAuthority composition (MOR-3821 C3 seam)."""
    radio = radio if radio is not None else _data2_radio()
    store = store if store is not None else _loaded_store()
    lane = kwargs.pop("lane", FakeLane())
    clock = kwargs.pop("clock", None)
    authority_kwargs: dict[str, Any] = {}
    if clock is not None:
        authority_kwargs["clock"] = clock
    authority = ManagedTxAuthority(
        lane,
        FakeConfigStore(kwargs.pop("tot_seconds", 10.0)),
        TxAbortFence(),
        provider_generation=7,
        attempt_timeout_seconds=kwargs.pop("attempt_timeout_seconds", 1.0),
        retry_delay_seconds=kwargs.pop("retry_delay_seconds", 2.0),
        **authority_kwargs,
    )
    queue: StubCommandQueue = kwargs.pop("queue", StubCommandQueue())
    handler = make_handler(
        radio=radio,
        store=store,
        authority=authority,
        queue=queue,
        service=StubCommandService(),
        **kwargs,
    )
    return handler, authority, lane, queue


async def _program_digu(handler):  # type: ignore[no-untyped-def]
    handler._radio.observe_store = handler._store  # noqa: SLF001
    outcome = await handler.on_command("modulation", ("0", "DIGU"))
    assert outcome.to_sender == ("modulation:0,DIGU;",)


async def _await_release_settled(
    authority: ManagedTxAuthority, clock: VirtualClock
) -> None:
    """Wait until the TX release has settled (MOR-4001, MOR-4075).

    The settle event that clears ``release_required`` and ``pending_effect``
    is reduced after the force-off effect lands, so closing the authority
    right after observing the effect races with disposal's clean-RX check.

    Virtual-clock (MOR-4075): the fast path returns without moving the
    clock; otherwise one ``elapse`` past the release-retry delay (2 s)
    fires every timer the settlement can wait on, then the caller asserts
    the settled state.
    """
    snapshot = await authority.snapshot()
    if not snapshot.state.release_required and snapshot.state.pending_effect is None:
        return
    await clock.elapse(5.0)


async def test_key_accepted_end_to_end() -> None:
    handler, authority, lane, _queue = _seam()
    await _program_digu(handler)
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,true;",)
    assert outcome.to_others == ("trx:0,true;",)
    assert [e.operation.name for e in lane.effects] == ["PTT_ON"]
    snapshot = await authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.PTT
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.close()


async def test_unkey_releases() -> None:
    handler, authority, _lane, _queue = _seam()
    await _program_digu(handler)
    assert (await handler.on_command("trx", ("0", "true"))).to_sender == (
        "trx:0,true;",
    )
    outcome = await handler.on_command("trx", ("0", "false"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ("trx:0,false;",)
    snapshot = await authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
    await authority.close()


async def test_key_unmanaged_always_refused() -> None:
    radio = _data2_radio()
    handler = make_handler(radio=radio, store=_loaded_store())
    await handler.on_command("modulation", ("0", "DIGU"))
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()


async def test_key_explicit_source_refused_without_ptt_write() -> None:
    handler, authority, lane, _queue = _seam()
    await _program_digu(handler)
    for source in ("mic1", "tci", "ipc"):
        outcome = await handler.on_command("trx", ("0", "true", source))
        assert outcome.to_sender == ("trx:0,false;",), source
        assert outcome.to_others == (), source
    assert lane.effects == []
    await authority.close()


async def test_key_competing_lease_refused() -> None:
    handler, authority, lane, _queue = _seam()
    await _program_digu(handler)
    assert (await handler.on_command("trx", ("0", "true"))).to_sender == (
        "trx:0,true;",
    )
    other = make_handler(
        radio=handler._radio,  # noqa: SLF001
        store=handler._store,  # noqa: SLF001
        owner="tci-client-9",
        authority=authority,
        queue=StubCommandQueue(),
        service=StubCommandService(),
    )
    await other.on_command("modulation", ("0", "DIGU"))
    outcome = await other.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()
    assert len(lane.effects) == 1
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.close()


async def test_key_radio_tx_refused() -> None:
    radio = _data2_radio()
    store = _loaded_store()
    authority = StubAuthority()
    authority.radio_tx = "radio transmits and no owner keyed it"
    handler = make_handler(
        radio=radio,
        store=store,
        authority=authority,
        queue=StubCommandQueue(),
        service=StubCommandService(),
    )
    await _program_digu(handler)
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()
    assert authority.submit_calls == []


async def test_key_remote_controller_refused() -> None:
    radio = _data2_radio()
    store = _loaded_store()
    authority = StubAuthority()
    controller = SimpleNamespace(mode="local")
    handler = make_handler(
        radio=radio,
        store=store,
        authority=authority,
        queue=StubCommandQueue(),
        service=StubCommandService(),
        controller_authority=controller,
    )
    await _program_digu(handler)
    controller.mode = "remote"
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()
    assert authority.submit_calls == []


async def test_key_without_prior_modulation_keys_current_input() -> None:
    """Gate handler:565 — no per-socket programming prerequisite: a bare
    ``trx:0,true`` on a fresh connection keys the current input when the
    radio is correctly configured and the authority admits it."""
    handler, authority, lane, _queue = _seam()
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,true;",)
    assert outcome.to_others == ("trx:0,true;",)
    assert [e.operation.name for e in lane.effects] == ["PTT_ON"]
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.close()


async def test_key_split_mismatch_refused() -> None:
    radio = _data2_radio()
    store = build_store(
        {
            FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("main", "freq_mode", "data_mode"): 2,
            FieldPath.active("sub", "freq_mode", "freq_hz"): 14_078_000,
            FieldPath.active("sub", "freq_mode", "mode"): "LSB",
            FieldPath.active("sub", "freq_mode", "data_mode"): 0,
            FieldPath.global_("tx_state", "split"): True,
        }
    )
    handler, authority, lane, _queue = _seam(radio=radio, store=store)
    await handler.on_command("modulation", ("0", "DIGU"))
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()
    assert [
        e.operation.name for e in lane.effects if e.operation.name == "PTT_ON"
    ] == []
    # A refused admission leaves the documented release debt (RX intent,
    # release owed; cf. the authority's own before_on tests): the explicit
    # unkey still answers, then force_off settles the debt before close.
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.force_off()
    await authority.close()


def _ic9700_radio() -> StubIcomRadio:
    radio = StubIcomRadio(model="IC-9700", profile=get_radio_profile("IC-9700"))
    radio.mod_inputs = {1: 0}  # MIC
    # The route asks for the command; the stub alone knows only DATA mode.
    radio.supports_command = radio.profile.command_map.has
    return radio


async def test_ic9700_digu_selects_its_lan_input_and_the_key_is_admitted() -> None:
    radio = _ic9700_radio()
    handler, authority, lane, _queue = _seam(radio=radio)
    await _program_digu(handler)
    assert radio.mod_inputs == {1: 5}
    read_back = AsyncMock(wraps=radio.get_data1_mod_input)
    radio.get_data1_mod_input = read_back
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,true;",)
    assert [e.operation.name for e in lane.effects] == ["PTT_ON"]
    read_back.assert_awaited()
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.close()


async def test_ic9700_digu_key_is_refused_when_its_input_reads_back_mic() -> None:
    radio = _ic9700_radio()
    handler, authority, lane, _queue = _seam(radio=radio)
    await _program_digu(handler)
    radio.mod_inputs[1] = 0  # the front panel moved back to MIC
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert [e for e in lane.effects if e.operation.name == "PTT_ON"] == []
    # The refusal leaves release debt: unkey, then force_off before close.
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.force_off()
    await authority.close()


async def test_key_mod_input_mismatch_refused() -> None:
    handler, authority, lane, _queue = _seam()
    await _program_digu(handler)
    handler._radio.mod_inputs[2] = 0  # noqa: SLF001  front panel moved to MIC
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()
    assert [
        e.operation.name for e in lane.effects if e.operation.name == "PTT_ON"
    ] == []
    # A refused admission leaves the documented release debt (RX intent,
    # release owed; cf. the authority's own before_on tests): the explicit
    # unkey still answers, then force_off settles the debt before close.
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.force_off()
    await authority.close()


async def test_key_truncated_tuple_refused() -> None:
    radio = _data2_radio()
    radio.fail_on.add("read_relative_vfo")
    store = build_store(
        {
            FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("main", "freq_mode", "data_mode"): 2,
            FieldPath.global_("tx_state", "split"): True,
        }
    )
    handler, authority, lane, _queue = _seam(radio=radio, store=store)
    await handler.on_command("modulation", ("0", "DIGU"))
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,false;",)
    assert outcome.to_others == ()
    assert [
        e.operation.name for e in lane.effects if e.operation.name == "PTT_ON"
    ] == []
    # A refused admission leaves the documented release debt (RX intent,
    # release owed; cf. the authority's own before_on tests): the explicit
    # unkey still answers, then force_off settles the debt before close.
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.force_off()
    await authority.close()


@pytest.mark.parametrize("receiver", ["main", "0"])
@pytest.mark.parametrize("unknown", [False, True])
async def test_key_refused_while_the_mode_is_unknown(
    receiver: str, unknown: bool
) -> None:
    """A mode the profile does not know keeps refusing TCI key-down.

    ``main`` is the Yaesu CAT adapter's receiver spelling and ``0`` the
    CI-V one; the store value is the shared ``UNKNOWN`` status. The known
    mode row is the control: the same tuple keys.
    """
    from rigplane.core.state_diagnostics import UNKNOWN_STATUS

    mode_path = FieldPath.active(receiver, "freq_mode", "mode")
    store = build_store(
        {
            FieldPath.active(receiver, "freq_mode", "freq_hz"): 14_074_000,
            mode_path: "USB",
            FieldPath.active(receiver, "freq_mode", "data_mode"): 0,
            FieldPath.global_("tx_state", "split"): False,
        }
    )
    handler, authority, lane, _queue = _seam(store=store)
    await handler.on_command("modulation", ("0", "USB"))
    if unknown:
        observe(store, mode_path, UNKNOWN_STATUS, at=2.0)
    outcome = await handler.on_command("trx", ("0", "true"))
    keyed = [e.operation.name for e in lane.effects if e.operation.name == "PTT_ON"]
    if unknown:
        assert outcome.to_sender == ("trx:0,false;",)
        assert outcome.to_others == ()
        assert keyed == []
    else:
        assert outcome.to_sender == ("trx:0,true;",)
        assert keyed == ["PTT_ON"]
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.force_off()
    await authority.close()


@pytest.mark.timeout(10)
async def test_disconnect_while_keyed_releases(
    virtual_clock: VirtualClock,
) -> None:
    """A disconnect while keyed releases the key (virtual-clock, MOR-4075).

    The key effect lands through loop callbacks, awaited with
    ``await_until``; the release settles without wall-clock sleeps.
    """
    handler, authority, lane, _queue = _seam(clock=virtual_clock)
    await _program_digu(handler)
    key_task = asyncio.ensure_future(handler.on_command("trx", ("0", "true")))
    try:
        await await_until(
            lambda: lane.effects,
            timeout=5.0,
            description="key effect to land",
        )
        await handler.on_disconnect()
        await asyncio.gather(key_task, return_exceptions=True)
    finally:
        if not key_task.done():
            key_task.cancel()
    await _await_release_settled(authority, virtual_clock)
    snapshot = await authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
    await authority.close()


@pytest.mark.timeout(10)
async def test_tot_expiry_bounds_keyed_over(
    virtual_clock: VirtualClock,
) -> None:
    """The TOT bound unkeys a keyed-over run (virtual-clock, MOR-4075).

    The authority's TOT deadline runs on the virtual clock, so
    ``elapse`` past the 0.05 s bound fires the force-off; the effect
    itself lands through loop callbacks, awaited with ``await_until``.
    """
    lane = FakeLane()
    handler, authority, _lane, _queue = _seam(
        lane=lane, tot_seconds=0.05, clock=virtual_clock
    )
    await _program_digu(handler)
    outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,true;",)
    assert outcome.to_others == ("trx:0,true;",)
    await virtual_clock.elapse(0.1)
    await await_until(
        lambda: any(
            effect.operation.name == "FORCE_RECEIVE" for effect in lane.effects
        ),
        timeout=5.0,
        description="TOT force-off effect to land",
    )
    await _await_release_settled(authority, virtual_clock)
    snapshot = await authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
    assert snapshot.configured_tot_seconds == 0.05
    await authority.close()


async def test_tot_disabled_holds_over_until_unkey() -> None:
    handler, authority, _lane, _queue = _seam(tot_seconds=None)
    await _program_digu(handler)
    async with asyncio.timeout(5.0):
        outcome = await handler.on_command("trx", ("0", "true"))
    assert outcome.to_sender == ("trx:0,true;",)
    snapshot = await authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.PTT
    assert snapshot.configured_tot_seconds is None
    assert snapshot.remaining_tot_seconds is None
    assert (await handler.on_command("trx", ("0", "false"))).to_sender == (
        "trx:0,false;",
    )
    await authority.close()


@pytest.mark.timeout(10)
async def test_cancellation_loses_key_race(
    virtual_clock: VirtualClock,
) -> None:
    """Cancelling a key held at admission leaves RX (virtual-clock, MOR-4075).

    The queue turn held at admission is a loop-callback event, awaited
    with ``await_until``; cancellation itself settles without timers.
    """
    handler, authority, lane, queue = _seam(clock=virtual_clock)
    queue.hold_ready = True
    await _program_digu(handler)
    key_task = asyncio.ensure_future(handler.on_command("trx", ("0", "true")))
    try:
        await await_until(
            lambda: queue.entries,
            timeout=5.0,
            description="queue to hold the key",
        )
        assert not key_task.done()
        key_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await key_task
    finally:
        queue.release_ready()
    snapshot = await authority.snapshot()
    assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
    assert lane.effects == []
    await authority.close()


async def test_tune_set_ignored_and_tune_drive_echoes() -> None:
    handler = make_handler(radio=StubIcomRadio(), store=_loaded_store())
    outcome = await handler.on_command("tune", ("0", "true"))
    assert outcome.to_sender == ("tune:0,false;",)
    assert outcome.to_others == ()
    outcome = await handler.on_command("tune_drive", ("0", "99"))
    assert outcome.to_sender == ("tune_drive:0,50;",)
    assert outcome.to_others == ()


async def test_tx_enable_managed_true() -> None:
    authority = StubAuthority()
    handler = make_handler(
        radio=StubIcomRadio(),
        store=_loaded_store(),
        authority=authority,
        queue=StubCommandQueue(),
        service=StubCommandService(),
    )
    assert (await handler.on_command("tx_enable", ("0",))).to_sender == (
        "tx_enable:0,true;",
    )
    outcome = await handler.on_command("tx_enable", ("0", "true"))
    assert outcome.to_sender == ("tx_enable:0,true;",)
    assert outcome.to_others == ()


@pytest.mark.timeout(10)
async def test_notifier_refresh_emits_external_change(
    virtual_clock: VirtualClock,
) -> None:
    """A store change reaches the notifier lines (virtual-clock, MOR-4075).

    The observation timestamp reads the virtual clock instead of the
    wall clock; ``refresh`` itself is a direct projection with no
    timers, and the server poll is never started here.
    """
    from rigplane.tci_adapter.server import TciAdapterServer

    store = _loaded_store()
    radio = StubIcomRadio()
    server = TciAdapterServer(
        radio=radio,
        state_store=store,
        host="127.0.0.1",
        port=0,
        poll_interval=0.01,
        clock=virtual_clock,
    )
    handler = make_handler(radio=radio, store=store)
    await handler.on_connect()
    from rigplane.core.state_pipeline_contracts import Observation, SourceMetadata

    store.apply(
        Observation(
            path=FieldPath.active("main", "freq_mode", "freq_hz"),
            value=14_080_000,
            source=SourceMetadata(
                source="poll_response",
                provider="test",
                transport="fake",
                native_id="tci",
            ),
            timestamp_monotonic=virtual_clock(),
            max_age=60.0,
        )
    )
    lines = await server.notifier.refresh()
    assert "vfo:0,0,14080000;" in lines
    assert "dds:0,14080000;" in lines
    assert "tx_frequency:14080000;" in lines
    await server.stop()
