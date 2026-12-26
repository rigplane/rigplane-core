"""MOR-1904: the key-down bound for a rigctld-issued key on an unmanaged radio.

A client that keys a serial/USB Icom and then dies leaves the transmitter up
with no bound anywhere in the product: ``_IcomSerialRadioBase`` arms no
supervisor, and ``release_session_tx`` deliberately writes nothing on an
unmanaged radio at socket close. This pins the bound that closes that hole and,
just as important, the conditions under which it must stay silent — a blind
timeout would take somebody else's over down.

**Vacuity trap, read before adding a test here.** ``StateStore.mark_stale_due``
is the store's *sole* freshness-decay entry point: "If nothing calls this,
fields never go STALE". A test that only advances the virtual clock leaves
the field FRESH forever and can pass without ever reaching the branch it claims
to cover. Any test asserting decay must call ``store.mark_stale_due(now=...)``
explicitly; any test asserting a *fresh* RX must seed an ``Observation`` whose
``max_age`` is wider than the elapsed virtual time.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    ObservationSource,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.core.tx_safety import BACKEND_MAX_KEY_DOWN_SECONDS
from rigplane.profiles import resolve_radio_profile
from rigplane.rigctld import handler as handler_mod
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.server import RigctldServer
from rigplane.runtime import tx_interlock
from rigplane.runtime.managed_radio_runtime import ManagedRadioRuntime
from rigplane.runtime.managed_tx_effect_service import managed_tx_effect_service
from rigplane.testing.timing import VirtualClock
from test_web_recovery_durable_off import _Provider

# Test-scale stand-in for BACKEND_MAX_KEY_DOWN_SECONDS, wide enough that a
# loaded loop cannot straddle the two deadlines the re-key test discriminates.
_BOUND, _TICK = 0.3, 0.03
_S1, _S2 = "rigctld-client-1", "rigctld-client-2"
# Wall time must never age an observation out from under a test; only
# ``mark_stale_due`` may (see the module docstring).
_MAX_AGE = 30.0
_PTT = FieldPath.global_("tx_state", "ptt")


class _Radio:
    """Unmanaged radio logging every legacy PTT write. Not a ``MagicMock``: one
    answers the ``managed_tx`` probe, so the unmanaged path could never be
    shown to stay unmanaged. The member is absent unless a test assigns it."""

    def __init__(self, *, fail_on: bool | None = None) -> None:
        self.profile = resolve_radio_profile(model="IC-7300")
        self.capabilities: set[str] = set()
        self.writes: list[bool] = []
        self._fail_on = fail_on

    async def set_ptt(self, on: bool) -> None:
        self.writes.append(on)
        if on is self._fail_on:
            raise ConnectionError("PTT write did not reach the rig")


@dataclass(slots=True)
class _Seat:
    radio: _Radio
    store: StateStore
    handler: RigctldHandler

    async def route(self, on: bool, session: str = _S1) -> None:
        await self.handler._route_ptt(on, session_id=session)  # noqa: SLF001

    @property
    def armed(self) -> bool:
        return self.handler._key_down_backstop_task is not None  # noqa: SLF001

    @property
    def rf(self) -> tx_interlock.RfState:
        return self.handler._resolve_rigctld_rf_state()  # noqa: SLF001


_Make = Callable[..., _Seat]


def _pin_clocks_to_virtual(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Put the arm/deadline reads and the store clock on virtual time.

    Only the handler module's ``time`` view is swapped: its ``asyncio`` stays
    real, so ``asyncio.sleep`` remains a timer on the virtual loop that only
    ``elapse`` fires and the test — not the ticker — moves time. (Pointing the
    module's ``asyncio.sleep`` at the clock instead would jump time forward on
    every tick and fire the bound inside the first settle.) ``FreshnessClock``
    is patched at the class so ``snapshot().generated_at_monotonic`` stays on
    the same scale as the virtual observation stamps.
    """
    monkeypatch.setattr(handler_mod, "time", SimpleNamespace(monotonic=virtual_clock))
    monkeypatch.setattr(FreshnessClock, "now", lambda self: virtual_clock.now)


def _observe(
    store: StateStore,
    ptt: bool,
    *,
    at: float,
    source: ObservationSource = "poll_response",
) -> None:
    """Seed a FRESH ``global.tx_state.ptt`` observed at virtual ``at``.

    Virtual ``clock.now`` throughout, because the RX veto compares the
    observation time against the arm instant and production stamps both from
    the same clock (``core/observation_adapter.py``). A stamp from a second
    domain would put the two on unrelated scales and quietly disable the veto.
    """
    store.apply(
        Observation(
            path=_PTT,
            value=ptt,
            source=SourceMetadata(source=source, provider="tests"),
            timestamp_monotonic=at,
            max_age=_MAX_AGE,
        )
    )


async def _past_the_bound(clock: VirtualClock) -> None:
    await clock.elapse(_BOUND * 1.6)


def _logged(
    caplog: pytest.LogCaptureFixture, level: int, phrase: str, *, tb: bool = False
) -> bool:
    return any(
        record.levelno == level
        and phrase in record.getMessage()
        and (record.exc_info is not None) is tb
        for record in caplog.records
    )


@pytest.fixture
def seat(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> _Make:
    """Build unmanaged seats on a test-scale bound, and retire their tickers."""
    monkeypatch.setattr(handler_mod, "_KEY_DOWN_BACKSTOP_SECONDS", _BOUND)
    monkeypatch.setattr(handler_mod, "_KEY_DOWN_BACKSTOP_TICK_SECONDS", _TICK)
    caplog.set_level(logging.DEBUG, logger=handler_mod.__name__)
    built: list[_Seat] = []

    def _make(
        *,
        ptt: bool | None = None,
        fail_on: bool | None = None,
        at: float | None = None,
    ) -> _Seat:
        radio = _Radio(fail_on=fail_on)
        store = StateStore()
        if ptt is not None:
            # Seeded BEFORE the handler exists, so it always predates the arm —
            # which is the ordering a real key produces. The stamp is virtual:
            # with the clocks pinned, real time is a second domain here.
            assert at is not None
            _observe(store, ptt, at=at)
        built.append(
            _Seat(
                radio, store, RigctldHandler(radio, RigctldConfig(), state_store=store)
            )  # type: ignore[arg-type]
        )
        return built[-1]

    yield _make

    for seated in built:
        seated.handler.stop_key_down_backstop()


@pytest.fixture
async def managed_seat(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[RigctldHandler, _Radio]]:
    """A real supervisor over a real effect service — no scripted double."""
    monkeypatch.setattr(handler_mod, "_KEY_DOWN_BACKSTOP_SECONDS", _BOUND)
    monkeypatch.setattr(handler_mod, "_KEY_DOWN_BACKSTOP_TICK_SECONDS", _TICK)
    runtime = ManagedRadioRuntime(
        "mor1904-test",
        service_factory=managed_tx_effect_service,
        provider_lifecycle=_Provider([]),
    )
    await runtime.replace_provider(ready=True)
    await runtime.request_fresh_ptt()  # seeds the OFF ``request_on`` demands
    radio = _Radio()
    radio.managed_tx = runtime  # type: ignore[attr-defined]
    yield RigctldHandler(radio, RigctldConfig()), radio  # type: ignore[arg-type]

    async def _noop() -> None:
        return None

    await runtime.shutdown(release_provider=_noop)


@pytest.mark.timeout(30)
async def test_an_unmanaged_key_that_is_never_unkeyed_is_forced_off(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The whole ticket, in the ordering a real key produces: the store holds
    the pre-key ``ptt=False``, our key starts the over, nothing observes it
    afterwards, and no unkey ever comes."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]
    assert _logged(caplog, logging.ERROR, "max key-down")


@pytest.mark.timeout(30)
async def test_an_unknown_rf_state_still_fires(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No RF truth at the deadline must not mean "assume the rig is idle".

    Since MOR-1810 this is a production route too: a key is accepted without
    a usable PTT reading and arms here. The other route is decay after a
    successful arm — pinned below."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat()

    assert rig.rf is tx_interlock.RfState.UNKNOWN
    await rig.route(True)
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_the_bound_survives_the_socket_that_keyed_it(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The central case. ``release_session_tx`` still writes nothing on an
    unmanaged radio — a standing decision — so the bound is what fires."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await rig.handler.release_session_tx(_S1)
    assert rig.radio.writes == [True]

    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_a_failed_backstop_unkey_is_logged_and_not_retried(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One attempt: retrying at a rig that is refusing writes is a second
    failure mode, not a recovery."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now, fail_on=False)

    await rig.route(True)
    await virtual_clock.elapse(_BOUND * 3)

    assert rig.radio.writes == [True, False]
    assert _logged(caplog, logging.ERROR, "forced unkey failed", tb=True)


@pytest.mark.timeout(30)
async def test_a_pre_key_rx_observation_does_not_void_the_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regression this suite was blind to. At the instant of a client
    ``T 1`` the store still holds the pre-key ``ptt=False``, FRESH for its whole
    TTL — our key made that observation wrong, not stale (MOR-1892). A veto that
    only asked "is RF RX?" voided the bound one tick after arming on every rig
    whose PTT is observable, i.e. exactly the rigs this ticket is about."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await virtual_clock.elapse(_TICK * 4)
    assert rig.armed  # the pre-key sample must not have vetoed

    await _past_the_bound(virtual_clock)

    # Not vacuous: the field is still FRESH and still reads RX at fire time, so
    # causality is the only thing that stopped the veto.
    assert rig.rf is tx_interlock.RfState.RX
    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_an_rx_write_echo_after_the_arm_does_not_void_the_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await virtual_clock.elapse(_TICK)
    _observe(rig.store, False, at=virtual_clock.now, source="write_echo")
    assert rig.store.snapshot().field(_PTT).source.source == "write_echo"
    await virtual_clock.elapse(_TICK * 4)

    assert rig.armed
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_an_rx_observation_older_than_the_arm_never_voids(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate is the observation's own timestamp, not when it was applied: a
    sample taken before our key describes the rig before our key, however late
    it lands."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat()  # empty at the arm, so the store's own ordering guard is idle
    before = virtual_clock.now

    await rig.route(True)
    _observe(rig.store, False, at=before - 0.01)  # sampled before the arm
    await _past_the_bound(virtual_clock)

    assert rig.rf is tx_interlock.RfState.RX
    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_rf_truth_that_decays_after_the_arm_still_fires(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production route to ``UNKNOWN``: we observed TX after our own key,
    then the field went STALE with the rig still keyed — polling stopped, the
    link degraded, the generation turned over. The causal gate is satisfied
    (that observation *is* newer than the arm), so a veto written as "not TX"
    rather than "RX" would void here and abandon the bound at exactly the
    moment nothing else is watching."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)
    keyed_at = virtual_clock.now

    await rig.route(True)
    # Virtual time must move for "after the arm" to exist on this clock: the
    # arm stamps keyed_at (the clock does not move during route), so the TX
    # confirmation has to land a tick later to satisfy the causal gate.
    await virtual_clock.elapse(_TICK)
    _observe(rig.store, True, at=virtual_clock.now)  # the rig confirms TX
    # Not vacuous: the causal precondition the veto rests on genuinely holds,
    # so a veto written as "not TX" rather than "RX" would void below.
    assert rig.store.snapshot().field(_PTT).last_observed_monotonic > keyed_at
    await virtual_clock.elapse(_TICK * 4)
    rig.store.mark_stale_due(now=virtual_clock.now + _MAX_AGE * 2)  # SOLE decay
    assert rig.rf is tx_interlock.RfState.UNKNOWN
    assert rig.armed

    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_an_rx_observed_after_the_arm_voids_the_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observed RX is the discriminator the disconnect path lacks: the rig came
    off the air by some other route, so this is no longer our over. Only an
    observation taken after the arm can say that."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat()

    await rig.route(True)
    # Virtual time must move for "after the arm" to exist on this clock.
    await virtual_clock.elapse(_TICK)
    _observe(rig.store, False, at=virtual_clock.now)
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True]
    assert not rig.armed


@pytest.mark.timeout(30)
async def test_an_rx_seen_once_stays_voided_after_the_field_goes_unknown(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The void latches. RF truth decays, so an implementation that only looks
    at the deadline would find UNKNOWN there and fire on a rig already down."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat()

    await rig.route(True)
    # Virtual time must move for "after the arm" to exist on this clock.
    await virtual_clock.elapse(_TICK)
    _observe(rig.store, False, at=virtual_clock.now)
    await virtual_clock.elapse(_TICK * 4)
    assert not rig.armed

    rig.store.mark_stale_due(now=virtual_clock.now + _MAX_AGE * 2)  # SOLE decay
    assert rig.rf is tx_interlock.RfState.UNKNOWN
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True]


@pytest.mark.timeout(30)
async def test_a_client_unkey_disarms_the_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await rig.route(False)
    assert not rig.armed
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_a_lost_client_unkey_keeps_the_bound_armed(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the disarm sits BELOW the write and never in a ``finally``: an unkey
    that RAISED never reached the rig, so dropping the bound on it would strand
    a keyed transmitter. Mirrors the web precedent MOR-1220 already pins."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=True, at=virtual_clock.now, fail_on=False)

    await rig.route(True)
    with pytest.raises(ConnectionError):
        await rig.route(False)
    assert rig.armed

    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False, False]


@pytest.mark.timeout(30)
async def test_a_second_sessions_unkey_disarms_the_first_sessions_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Either polarity, any session: the rig has one PTT, not one per socket."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await rig.route(False, _S2)
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True, False]


@pytest.mark.timeout(30)
async def test_a_second_sessions_key_replaces_the_first_sessions_deadline(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One slot, restart-on-key: a later key supersedes the earlier deadline,
    and the fire must name the session that is actually transmitting."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)

    await rig.route(True)
    await virtual_clock.elapse(_BOUND * 0.5)
    await rig.route(True, _S2)

    await virtual_clock.elapse(_BOUND * 0.75)  # past s1's original deadline
    assert rig.radio.writes == [True, True]

    await virtual_clock.elapse(_BOUND * 0.75)  # past s2's
    assert rig.radio.writes == [True, True, False]
    assert _logged(caplog, logging.ERROR, _S2)


@pytest.mark.timeout(30)
async def test_a_managed_radio_arms_no_bound(
    managed_seat: tuple[RigctldHandler, _Radio],
    virtual_clock: VirtualClock,
) -> None:
    """The supervisor keeps its own watchdog; a second bound behind its back
    would de-key an over it believes it still owns."""
    handler, radio = managed_seat

    await handler._route_ptt(True, session_id=_S1)  # noqa: SLF001
    assert handler._key_down_backstop_task is None  # noqa: SLF001
    await _past_the_bound(virtual_clock)

    assert radio.writes == []


@pytest.mark.timeout(30)
async def test_a_key_this_seat_never_issued_arms_no_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rig is keyed — by the front panel, or another ingress. A key this
    seat never issued is not its to time out (MOR-1175)."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=True, at=virtual_clock.now)

    assert not rig.armed
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == []


@pytest.mark.timeout(30)
async def test_a_key_write_that_raises_arms_no_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arm below the write: a key that never reached the rig started no over."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(fail_on=True)

    with pytest.raises(ConnectionError):
        await rig.route(True)
    assert not rig.armed
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True]


@pytest.mark.timeout(30)
async def test_server_stop_cancels_an_outstanding_bound(
    seat: _Make,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shutdown adds no write path (owner question 1): it cancels and says so."""
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    rig = seat(ptt=False, at=virtual_clock.now)
    server = RigctldServer(rig.radio, RigctldConfig(), _handler=rig.handler)  # type: ignore[arg-type]

    await rig.route(True)
    await server.stop()

    assert not rig.armed
    await _past_the_bound(virtual_clock)

    assert rig.radio.writes == [True]
    assert _logged(caplog, logging.WARNING, "shutdown cancelled")


def test_the_bound_is_the_shared_backend_maximum() -> None:
    """Imported, never re-spelled — the requirement MOR-1220 made explicit."""
    assert (
        handler_mod._KEY_DOWN_BACKSTOP_SECONDS  # noqa: SLF001
        == BACKEND_MAX_KEY_DOWN_SECONDS
        == 180.0
    )

    source = Path(handler_mod.__file__).read_text(encoding="utf-8")
    assert "_KEY_DOWN_BACKSTOP_SECONDS: float = BACKEND_MAX_KEY_DOWN_SECONDS" in source

    backstop = "".join(
        inspect.getsource(member)
        for member in (
            RigctldHandler._arm_key_down_backstop,  # noqa: SLF001
            RigctldHandler._void_key_down_backstop,  # noqa: SLF001
            RigctldHandler._run_key_down_backstop,  # noqa: SLF001
            RigctldHandler.stop_key_down_backstop,
        )
    )
    assert "180" not in backstop
