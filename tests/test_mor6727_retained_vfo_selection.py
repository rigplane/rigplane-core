"""MOR-6727: the kept VFO selection on a link that cannot re-read it.

The Xiegu G7250 over LAN never reports a VFO change made on the radio's
own panel (``[vfo].front_panel_vfo_change_by_transport``, MOR-4565), so an
ACK-stamped ``receiver.<rx>.vfo.active_slot`` observation can never be
re-read on that link. It stays FRESH until something contradicts it:

* a new CI-V session (reconnect) clears the whole store;
* a failed select withdraws the claim;
* a different select overwrites it;
* a verified write that resolves differently drops it (the write path's
  mismatch / failure handling).

Every other radio and link keeps the expiring observation it always had.
"""

from __future__ import annotations

import pytest

from rigplane.core.radio_transport import RadioTransport
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.profiles import get_radio_profile
from rigplane.runtime._civ_rx import (  # noqa: SLF001
    _OBSERVATION_MAX_AGE_SECONDS,
    _observation_max_age,
)

_ACTIVE_SLOT = FieldPath.active_slot("0")
_SLOT_A_FREQ = FieldPath.vfo_slot("0", "A", "freq_mode", "freq_hz")


def _ttl(model: str, path: FieldPath, transport: RadioTransport | None) -> float | None:
    return _observation_max_age(get_radio_profile(model), path, transport=transport)


class TestRetainedSelectionTtl:
    @pytest.mark.parametrize("transport", list(RadioTransport))
    def test_g7250_lan_selection_never_expires(
        self, transport: RadioTransport
    ) -> None:
        ttl = _ttl("G7250", _ACTIVE_SLOT, transport)
        if transport is RadioTransport.LAN:
            assert ttl is None
        else:
            assert ttl == _OBSERVATION_MAX_AGE_SECONDS[
                ("receiver", "vfo", "active_slot")
            ]

    def test_g7250_lan_selection_without_transport_keeps_the_old_ttl(self) -> None:
        # Profile-only callers (no live link) cannot know the link, so they
        # keep the expiring stamp they always had.
        assert _ttl("G7250", _ACTIVE_SLOT, None) == _OBSERVATION_MAX_AGE_SECONDS[
            ("receiver", "vfo", "active_slot")
        ]

    def test_g7250_lan_other_leaves_still_expire(self) -> None:
        # The retention is scoped to the selection leaf: the selected
        # frequency keeps whatever stamp it always had (never None here).
        assert _ttl("G7250", FieldPath.active("0", "freq_mode", "freq_hz"),
                     RadioTransport.LAN) is not None

    @pytest.mark.parametrize("model", ["IC-7300", "IC-705", "IC-9700", "X6100"])
    @pytest.mark.parametrize(
        "transport", [RadioTransport.LAN, RadioTransport.SERIAL, None]
    )
    def test_other_radios_keep_the_expiring_selection(
        self, model: str, transport: RadioTransport | None
    ) -> None:
        assert _ttl(model, _ACTIVE_SLOT, transport) == _OBSERVATION_MAX_AGE_SECONDS[
            ("receiver", "vfo", "active_slot")
        ]

    @pytest.mark.parametrize("model", ["IC-7300", "IC-705", "G7250"])
    def test_only_the_g7250_declares_an_unreported_link(self, model: str) -> None:
        profile = get_radio_profile(model)
        for transport in RadioTransport:
            assert profile.front_panel_vfo_change_unreported(transport) is (
                model == "G7250" and transport is RadioTransport.LAN
            )


def _observation(
    path: FieldPath, value: object, *, at: float, max_age: float | None
) -> Observation:
    return Observation(
        path=path,
        value=value,
        source=SourceMetadata(
            source="command_response",
            provider="test",
            transport="fake",
            native_id="vfo-select-ack",
        ),
        timestamp_monotonic=at,
        max_age=max_age,
    )


class TestRetainedSelectionAgeAndDrop:
    def test_never_stamped_selection_survives_the_old_ttl(self) -> None:
        clock = FreshnessClock(start=1_000.0)
        store = StateStore(freshness_clock=clock)
        store.apply(_observation(_ACTIVE_SLOT, "B", at=1_000.0, max_age=None))
        clock.advance(6.0)
        assert store.mark_stale_due().freshness == ()
        assert store.snapshot().field(_ACTIVE_SLOT).value == "B"

    def test_finite_stamped_selection_still_ages(self) -> None:
        clock = FreshnessClock(start=1_000.0)
        store = StateStore(freshness_clock=clock)
        store.apply(_observation(_ACTIVE_SLOT, "B", at=1_000.0, max_age=5.0))
        clock.advance(6.0)
        assert [t.path for t in store.mark_stale_due().freshness] == [_ACTIVE_SLOT]

    def test_different_selection_overwrites(self) -> None:
        store = StateStore(freshness_clock=FreshnessClock(start=1_000.0))
        store.apply(_observation(_ACTIVE_SLOT, "A", at=1_000.0, max_age=None))
        store.apply(_observation(_ACTIVE_SLOT, "B", at=1_001.0, max_age=None))
        assert store.snapshot().field(_ACTIVE_SLOT).value == "B"

    def test_new_generation_drops_the_kept_selection(self) -> None:
        # Reconnect / a new CI-V session: the store advance clears every
        # entry, so a selection kept by TTL alone cannot survive it.
        store = StateStore(freshness_clock=FreshnessClock(start=1_000.0))
        store.apply(_observation(_ACTIVE_SLOT, "B", at=1_000.0, max_age=None))
        store.begin_provider_generation()
        with pytest.raises(KeyError):
            store.snapshot().field(_ACTIVE_SLOT)

    def test_failed_selection_withdraws_the_claim(self) -> None:
        store = StateStore(freshness_clock=FreshnessClock(start=1_000.0))
        store.apply(_observation(_ACTIVE_SLOT, "B", at=1_000.0, max_age=None))
        store.discard((_ACTIVE_SLOT,))
        with pytest.raises(KeyError):
            store.snapshot().field(_ACTIVE_SLOT)


@pytest.mark.asyncio
async def test_lan_select_keeps_a_fresh_selection_past_the_old_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end on the G7250 LAN link: the select ACK keeps activeSlot.

    The entry carries no expiry (``max_age is None``), so the freshness
    service cannot age it past the old 5 s TTL; a different select
    overwrites it; a new provider generation (reconnect) drops it.
    """
    from test_g7250_local_api import (  # noqa: PLC0415
        _G7250OperatorFake,
        _http_state,
        _run,
        _station,
        _addr,
    )

    async with _station(monkeypatch, lan=True, fake=_G7250OperatorFake()) as (
        web,
        radio,
        _fake,
        entries,
        executed,
        poller,
    ):
        from rigplane.core.radio_transport import (  # noqa: PLC0415
            control_transport_of,
        )

        assert control_transport_of(radio) is RadioTransport.LAN
        host, port = _addr(web)
        await _run(web, entries, executed, "set_vfo", {"vfo": "B"})
        store = poller._state_store  # noqa: SLF001
        entry = store.snapshot().field(_ACTIVE_SLOT)
        assert entry.value == "B"
        assert entry.max_age is None
        assert _ACTIVE_SLOT not in {
            transition.path for transition in store.mark_stale_due().freshness
        }

        served = await _http_state(host, port)
        assert served["main"]["activeSlot"] == "B"
        assert served["fieldStatus"]["main.activeSlot"]["freshness"] == "fresh"

        await _run(web, entries, executed, "set_vfo", {"vfo": "A"})
        assert store.snapshot().field(_ACTIVE_SLOT).value == "A"

        # A reconnect (a new CI-V session) contradicts the kept selection.
        store.begin_provider_generation()
        with pytest.raises(KeyError):
            store.snapshot().field(_ACTIVE_SLOT)
