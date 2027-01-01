"""MOR-7065: what ``trx`` tells a TCI program, over the real TX authority."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import FreshnessClock, StateStore
from rigplane.core.tx_observation import OBSERVED_PTT_PATH, ObservedPtt
from rigplane.runtime.managed_tx_authority import (
    RELEASE_CHECK_DELAY_S,
    ManagedTxAuthority,
)
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.tci.handler import CommandOutcome
from rigplane.tci_adapter import handler as handler_module
from rigplane.testing.timing import VirtualClock
from tci_adapter_stub import (
    StubCommandQueue,
    StubCommandService,
    StubIcomRadio,
    make_handler,
    observe,
)
from test_managed_tx_authority import FakeConfigStore, FakeLane

_ON, _OFF = "trx:0,true;", "trx:0,false;"
_PTT = FieldPath.global_("tx_state", "ptt")


@pytest.fixture
async def tci(virtual_clock: VirtualClock) -> AsyncIterator[SimpleNamespace]:
    """Programs ``a`` and ``b`` on one authority; ``answer`` is the radio's."""
    freshness = FreshnessClock(start=virtual_clock.now)
    store = StateStore(freshness_clock=freshness)
    authority = ManagedTxAuthority(
        FakeLane(),
        FakeConfigStore(60.0),
        TxAbortFence(),
        provider_generation=7,
        attempt_timeout_seconds=1.0,
        retry_delay_seconds=2.0,
        clock=virtual_clock,
    )
    queue = StubCommandQueue()

    def program(owner: str) -> object:
        return make_handler(
            StubIcomRadio(),
            store,
            owner=owner,
            authority=authority,
            queue=queue,
            service=StubCommandService(),
        )

    async def elapse(seconds: float) -> None:
        freshness.advance(seconds)
        await virtual_clock.elapse(seconds)

    async def answer(value: ObservedPtt) -> None:
        # As the radio backends publish it: a failed or garbled read is unknown.
        # The older field is not to be trusted here: it can miss an answer, and
        # a garbled one writes "off" into it.
        await elapse(0.1)
        now = virtual_clock.now
        observe(store, _PTT, False, at=now, max_age=2.0)
        observe(store, OBSERVED_PTT_PATH, value, at=now, max_age=2.0)

    async def send(program: object, *args: str) -> CommandOutcome:
        outcome = await program.on_command("trx", ("0", *args))  # type: ignore[attr-defined]
        await elapse(0)  # the radio confirms the write
        return outcome

    a, b = program("tci-client-1"), program("tci-client-2")
    yield SimpleNamespace(
        a=a,
        b=b,
        send=send,
        answer=answer,
        now=a.notifier.trx_line,  # type: ignore[attr-defined]
        elapse=elapse,
        authority=authority,
    )
    await (await authority.submit_force_off()).wait_settlement()
    await elapse(5)
    await authority.close()


async def test_a_refused_off_tells_only_its_sender_that_the_radio_transmits(
    tci: SimpleNamespace,
) -> None:
    assert (await tci.send(tci.a, "true")).to_sender == (_ON,)

    refused = await tci.send(tci.b, "false")

    assert (refused.to_sender, refused.to_others) == ((_ON,), ())
    assert tci.now() == _ON
    assert tci.authority.tx_holder_nowait() == "tci-client-1"


async def test_a_reading_that_lags_behind_a_key_or_release_is_not_told(
    tci: SimpleNamespace,
) -> None:
    await tci.answer(ObservedPtt.OFF)
    await tci.send(tci.a, "true")
    assert tci.now() == _ON
    await tci.answer(ObservedPtt.OFF)  # read before the radio keyed
    assert tci.now() == _ON
    await tci.answer(ObservedPtt.ON)
    await tci.elapse(RELEASE_CHECK_DELAY_S)
    assert tci.now() == _ON

    await tci.send(tci.a, "false")
    assert (await tci.send(tci.b)).to_sender == (_OFF,)
    await tci.answer(ObservedPtt.ON)  # read before the radio dropped
    assert tci.now() == _OFF
    await tci.answer(ObservedPtt.OFF)
    await tci.elapse(RELEASE_CHECK_DELAY_S)
    assert tci.now() == _OFF


async def test_a_radio_that_kept_transmitting_is_told_until_it_says_receive(
    tci: SimpleNamespace,
) -> None:
    await tci.send(tci.a, "true")
    await tci.answer(ObservedPtt.ON)
    await tci.send(tci.a, "false")
    await tci.elapse(RELEASE_CHECK_DELAY_S)
    assert tci.now() == _OFF  # the only reading is from before the release
    await tci.answer(ObservedPtt.ON)
    assert tci.now() == _ON

    await tci.elapse(10)  # the radio's answers stop, its last one stands
    assert tci.now() == _ON
    await tci.answer(ObservedPtt.UNKNOWN)  # a read that failed is no answer
    assert tci.now() == _ON
    again = await tci.send(tci.a, "false")
    assert (again.to_sender, again.to_others) == ((_ON,), ())

    await tci.answer(ObservedPtt.OFF)
    assert tci.now() == _OFF


async def test_an_answer_lost_to_a_failed_read_before_the_next_poll_stands(
    tci: SimpleNamespace,
) -> None:
    """Nothing asks for the state between the answer and the failed read."""
    await tci.answer(ObservedPtt.OFF)
    assert tci.now() == _OFF

    await tci.answer(ObservedPtt.ON)
    await tci.answer(ObservedPtt.UNKNOWN)
    assert tci.now() == _ON

    await tci.answer(ObservedPtt.OFF)
    await tci.answer(ObservedPtt.UNKNOWN)
    assert tci.now() == _OFF


async def test_a_key_of_ours_ends_only_on_a_current_receive_answer(
    tci: SimpleNamespace,
) -> None:
    await tci.send(tci.a, "true")
    await tci.elapse(RELEASE_CHECK_DELAY_S)
    await tci.answer(ObservedPtt.OFF)
    assert tci.now() == _OFF
    await tci.elapse(10)  # that answer has expired: unknown, and we hold the key
    assert tci.now() == _ON


async def test_an_off_while_the_link_is_lost_is_told_as_receive(
    tci: SimpleNamespace,
) -> None:
    """The last reading is from our own transmission: it says nothing any more."""
    await tci.send(tci.a, "true")
    await tci.elapse(RELEASE_CHECK_DELAY_S)
    await tci.answer(ObservedPtt.ON)
    tci.authority._provider_generation = None  # noqa: SLF001

    assert (await tci.send(tci.a, "false")).to_sender == (_OFF,)
    await tci.elapse(RELEASE_CHECK_DELAY_S)
    assert tci.now() == _OFF

    tci.authority._provider_generation = 7  # noqa: SLF001
    await tci.answer(ObservedPtt.ON)  # the link is back, the radio still transmits
    assert tci.now() == _ON


async def test_a_late_answer_to_an_off_does_not_hide_the_next_programs_key(
    tci: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A's release is done; before its answer goes out, B has keyed."""
    await tci.send(tci.a, "true")
    release = handler_module.execute_managed_ptt

    async def then_b_keys(**kwargs: object) -> object:
        receipt = await release(**kwargs)  # type: ignore[arg-type]
        monkeypatch.setattr(handler_module, "execute_managed_ptt", release)
        assert (await tci.send(tci.b, "true")).to_sender == (_ON,)
        return receipt

    monkeypatch.setattr(handler_module, "execute_managed_ptt", then_b_keys)
    answer = await tci.send(tci.a, "false")

    assert (answer.to_sender, answer.to_others) == ((_ON,), (_ON,))
    assert tci.authority.tx_holder_nowait() == "tci-client-2"
