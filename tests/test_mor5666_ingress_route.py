"""MOR-5666 (D4): an ingress that keyed raw releases raw.

A rigctld ``T 1`` that lands while ``radio.managed_tx is None`` — the initial
fetch of a full connect, the silent-radio late tail, or after an owner
disconnect + connect — keys raw with the key-down bound. When the arm then
publishes the supervisor, the release must still follow the key's path: on
``main`` the unkey re-decided raw-or-supervised at release time, the
supervisor answered STALE for a lease the session never held, and NOTHING
was written — the rig stayed keyed until its own TOT. A2 (client ``T 0``)
and A3 (backstop expiry) pin exactly one OFF on the wire; A keeps the
MOR-1175 rule that a ``T 0`` with no key outstanding writes nothing.

The seats are real: ``RigctldHandler`` over ``ManagedRadioRuntime`` with the
real effect service; only the radio's raw write and the provider lifecycle
are fakes built from the producer's types. ``_route_ptt`` returning without
raising is what ``_cmd_set_ptt`` maps to ``RPRT 0``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from rigplane.core.state_store import StateStore
from rigplane.rigctld import handler as handler_mod
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.runtime.managed_radio_runtime import ManagedRadioRuntime
from rigplane.runtime.managed_tx_effect_service import managed_tx_effect_service
from rigplane.testing.timing import VirtualClock
from test_rigctld_key_down_backstop import (
    _BOUND,
    _S1,
    _TICK,
    _Radio,
    _observe,
    _pin_clocks_to_virtual,
)
from test_web_recovery_durable_off import _Provider


async def _release_noop() -> None:
    return None


async def _publish(radio: _Radio, provider: _Provider) -> ManagedRadioRuntime:
    """The arm landing between key and release: a real supervisor appears."""
    runtime = ManagedRadioRuntime(
        "mor5666-test",
        service_factory=managed_tx_effect_service,
        provider_lifecycle=provider,
    )
    await runtime.replace_provider(ready=True)
    await runtime.request_fresh_ptt()  # seeds the OFF ``request_on`` demands
    radio.managed_tx = runtime  # type: ignore[attr-defined]
    return runtime


@pytest.fixture
async def raw_keyed_seat() -> AsyncIterator[tuple[_Radio, _Provider, RigctldHandler]]:
    """An unmanaged seat with one raw rigctld key outstanding."""
    radio = _Radio()
    provider = _Provider([])
    handler = RigctldHandler(radio, RigctldConfig())  # type: ignore[arg-type]
    await handler._route_ptt(True, session_id=_S1)  # noqa: SLF001
    assert radio.writes == [True]
    try:
        yield radio, provider, handler
    finally:
        handler.stop_key_down_backstop()
        runtime = getattr(radio, "managed_tx", None)
        if runtime is not None:
            await runtime.shutdown(release_provider=_release_noop)


@pytest.mark.timeout(30)
async def test_unkey_after_publication_follows_the_raw_keys_path(
    raw_keyed_seat: tuple[_Radio, _Provider, RigctldHandler],
) -> None:
    """A2: ``T 1`` raw, supervisor published, ``T 0`` -> exactly one OFF.

    RED on main: the unkey was routed to the fresh supervisor, answered STALE,
    and wrote nothing.
    """
    radio, provider, handler = raw_keyed_seat
    await _publish(radio, provider)

    await handler._route_ptt(False, session_id=_S1)  # noqa: SLF001  # == RPRT 0

    assert radio.writes == [True, False]
    assert "ptt(off)" not in provider.log


@pytest.mark.timeout(30)
async def test_unkey_with_no_outstanding_key_writes_nothing() -> None:
    """A (MOR-1175, green on main): ``T 0`` with no key -> RPRT 0, no write."""
    radio = _Radio()
    provider = _Provider([])
    await _publish(radio, provider)
    handler = RigctldHandler(radio, RigctldConfig())  # type: ignore[arg-type]
    try:
        await handler._route_ptt(False, session_id=_S1)  # noqa: SLF001

        assert radio.writes == []
        assert "ptt(off)" not in provider.log
    finally:
        runtime = getattr(radio, "managed_tx", None)
        assert runtime is not None
        await runtime.shutdown(release_provider=_release_noop)


@pytest.mark.timeout(30)
async def test_backstop_expiry_after_publication_writes_one_raw_off(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A3: same raw key, no ``T 0``: the bound fires -> exactly one OFF.

    RED on main: the expiry re-entered ``_route_ptt`` and hit the same STALE
    decline as A2, so the bound's forced unkey wrote nothing.
    """
    monkeypatch.setattr(handler_mod, "_KEY_DOWN_BACKSTOP_SECONDS", _BOUND)
    monkeypatch.setattr(handler_mod, "_KEY_DOWN_BACKSTOP_TICK_SECONDS", _TICK)
    _pin_clocks_to_virtual(virtual_clock, monkeypatch)
    radio = _Radio()
    store = StateStore()
    # Seeded BEFORE the arm, as a real pre-key observation: the RX veto may
    # fire only on RF truth this seat's key could have caused.
    _observe(store, False, at=virtual_clock.now)
    provider = _Provider([])
    handler = RigctldHandler(radio, RigctldConfig(), state_store=store)  # type: ignore[arg-type]
    try:
        await handler._route_ptt(True, session_id=_S1)  # noqa: SLF001
        assert radio.writes == [True]
        await _publish(radio, provider)

        await virtual_clock.elapse(_BOUND * 1.6)

        assert radio.writes == [True, False]
        assert "ptt(off)" not in provider.log
    finally:
        handler.stop_key_down_backstop()
        runtime = getattr(radio, "managed_tx", None)
        if runtime is not None:
            await runtime.shutdown(release_provider=_release_noop)
