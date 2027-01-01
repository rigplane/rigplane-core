"""Controller capabilities fence transport groups before retained TX cleanup."""

from __future__ import annotations

import asyncio

import pytest

from test_managed_tx_authority import authority as managed_authority

from rigplane.runtime._poller_types import (
    CommandQueue,
    PttOff,
    SetFreq,
    validate_command_queue_entry_currency,
)
from rigplane.runtime.controller_authority import (
    ControllerAuthority,
    ControllerError,
    ControllerHeartbeatTrace,
    ControllerStatus,
    decode_controller_heartbeat_trace,
)
from rigplane.runtime.managed_tx_state import ActuationOperation, ManagedTxOutcome
from rigplane.testing.timing import VirtualClock


class Safety:
    def __init__(self) -> None:
        self.now = 10.0
        self.safe = True
        self.cleanup_started = asyncio.Event()
        self.cleanup_release = asyncio.Event()
        self.cleanup_release.set()
        self.cleanups = 0

    async def cleanup(self) -> None:
        self.cleanups += 1
        self.cleanup_started.set()
        await self.cleanup_release.wait()

    def authority(self) -> ControllerAuthority:
        return ControllerAuthority(
            ready=lambda: self.safe,
            cleanup=self.cleanup,
            clock=lambda: self.now,
        )


@pytest.mark.parametrize(
    "kinds", [("browser", "browser"), ("browser", "pro"), ("pro", "pro")]
)
async def test_atomic_acquire_and_no_client_selected_identity(kinds) -> None:
    safety = Safety()
    authority = safety.authority()
    # MOR-3534: local mode opens a multi-client session instead of refusing;
    # arming the exclusive mode ends it.
    local = authority.acquire(kinds[0])
    await authority.set_mode("remote")
    with pytest.raises(ControllerError, match="controller_invalid"):
        authority.credential(local["controller_key"])

    async def acquire(kind):
        try:
            return authority.acquire(kind)
        except ControllerError as exc:
            return exc.code

    results = await asyncio.gather(*(acquire(kind) for kind in kinds))
    winner = next(item for item in results if isinstance(item, dict))
    assert results.count("controller_busy") == 1
    assert len(winner["controller_key"]) == 64
    assert winner["ttl_ms"] == 6000
    assert winner["heartbeat_ms"] == 2000
    assert winner["controller_key"] not in repr(authority.status())
    await authority.release(winner["controller_key"])


async def test_only_primary_renews_and_duplicate_primary_is_refused() -> None:
    safety = Safety()
    authority = safety.authority()
    await authority.set_mode("remote")
    grant = authority.acquire("pro")
    key = grant["controller_key"]
    primary = authority.attach(key, "primary", "native")
    auxiliary = authority.attach(key, "auxiliary", "frontend")
    with pytest.raises(ControllerError, match="controller_busy"):
        authority.attach(key, "primary", "second")
    for invalid in (None, "wrong", key + ",duplicate", "я" * 64):
        with pytest.raises(ControllerError, match="controller_invalid"):
            authority.attach(invalid, "auxiliary", "bad")
    safety.now += 4
    with pytest.raises(ControllerError, match="controller_primary_required"):
        authority.heartbeat(auxiliary)
    assert authority.heartbeat(primary)["type"] == "controller_heartbeat"
    safety.now += 4
    authority.validate(auxiliary)
    await authority.release(key)


@pytest.mark.timeout(5)
@pytest.mark.parametrize("mode", ["local", "remote"])
async def test_a_vanished_client_is_ended_at_its_deadline(
    virtual_clock: VirtualClock, mode: str
) -> None:
    # The key it held stays on the air until then (MOR-6997). Nobody asks the
    # authority anything meanwhile: only its own watchdog can end the client.
    released: list[float] = []

    async def release(*_: object) -> None:
        released.append(virtual_clock.now)

    authority = ControllerAuthority(
        ready=lambda: True,
        cleanup=release,
        clock=virtual_clock,
        release_session=release,
    )
    await authority.set_mode(mode)
    start = virtual_clock.now
    key = authority.acquire("pro")["controller_key"]
    primary = authority.attach(key, "primary", "native")
    await virtual_clock.elapse(0.1)
    authority.heartbeat(primary)
    await virtual_clock.elapse(3)
    authority.heartbeat(primary)  # moves the deadline to 9.1 s
    await virtual_clock.elapse(5.9)
    assert released == []
    await virtual_clock.elapse(0.2)
    assert [round(at - start, 3) for at in released] == [9.1]


@pytest.mark.timeout(5)
async def test_each_vanished_session_is_ended_at_its_own_deadline(
    virtual_clock: VirtualClock,
) -> None:
    released: list[tuple[str, float]] = []

    async def release(*args: object) -> None:
        released.append((str(args[0]) if args else "", virtual_clock.now))

    authority = ControllerAuthority(
        ready=lambda: True,
        cleanup=release,
        clock=virtual_clock,
        release_session=release,
    )
    start = virtual_clock.now
    tickets = [
        authority.attach(authority.acquire("pro")["controller_key"], "primary", name)
        for name in ("a", "b")
    ]
    await virtual_clock.elapse(0.1)
    authority.heartbeat(tickets[0])
    await virtual_clock.elapse(0.8)
    authority.heartbeat(tickets[1])
    await virtual_clock.elapse(8)
    assert [(owner, round(at - start, 3)) for owner, at in released] == [
        (tickets[0].tx_owner, 6.1),
        (tickets[1].tx_owner, 6.9),
    ]


@pytest.mark.timeout(5)
@pytest.mark.parametrize("mode", ["local", "remote"])
async def test_heartbeat_trace_records_only_handled_beats_and_survives_expiry(
    virtual_clock: VirtualClock, mode: str
) -> None:
    safety = Safety()
    authority = ControllerAuthority(
        ready=lambda: safety.safe, cleanup=safety.cleanup, clock=virtual_clock
    )
    await authority.set_mode(mode)
    grant = authority.acquire("pro")
    key = grant["controller_key"]
    assert isinstance(key, str)
    primary = authority.attach(key, "primary", "native")
    auxiliary = authority.attach(key, "auxiliary", "aux")
    decoded = decode_controller_heartbeat_trace(authority.status(key=key))
    assert decoded is not None and decoded["active"] == {
        "generation": grant["generation"],
        "handled_heartbeat_gaps_ms": [],
        "last_heartbeat_age_ms": None,
    }

    authority.heartbeat(primary)
    for gap_ms in (250, 500, 750, 1000, 1250, 1500, 1750):
        virtual_clock.advance(0.125)
        with pytest.raises(ControllerError, match="controller_primary_required"):
            authority.heartbeat(auxiliary)
        virtual_clock.advance(gap_ms / 1000 - 0.125)
        authority.heartbeat(primary)

    expected_gaps = [750, 1000, 1250, 1500, 1750]
    expected: ControllerHeartbeatTrace = {
        "active": {
            "generation": primary.generation,
            "handled_heartbeat_gaps_ms": expected_gaps,
            "last_heartbeat_age_ms": 0,
        },
        "recent_lapses": [],
    }
    assert decode_controller_heartbeat_trace(authority.status(key=key)) == expected

    virtual_clock.advance(6.25)
    with pytest.raises(ControllerError, match="controller_invalid"):
        authority.heartbeat(primary)
    await authority.settle()
    lapse = {
        "generation": primary.generation,
        "handled_heartbeat_gaps_ms": expected_gaps,
        "last_heartbeat_age_ms": 6250,
        "reason": "expired",
    }
    assert decode_controller_heartbeat_trace(authority.status()) == {
        "active": None,
        "recent_lapses": [lapse],
    }

    fresh = authority.acquire("pro")
    fresh_key = fresh["controller_key"]
    assert isinstance(fresh_key, str)
    new_primary = authority.attach(fresh_key, "primary", "fresh")
    with pytest.raises(ControllerError, match="controller_invalid"):
        authority.heartbeat(primary)
    authority.heartbeat(new_primary)
    virtual_clock.advance(0.5)
    authority.detach(new_primary)
    await authority.settle()
    assert decode_controller_heartbeat_trace(authority.status()) == {
        "active": None,
        "recent_lapses": [
            lapse,
            {
                "generation": new_primary.generation,
                "handled_heartbeat_gaps_ms": [],
                "last_heartbeat_age_ms": 500,
                "reason": "primary_detached",
            },
        ],
    }


@pytest.mark.timeout(5)
async def test_recent_lapses_are_bounded_and_local_sessions_keep_separate_traces(
    virtual_clock: VirtualClock,
) -> None:
    safety = Safety()
    authority = ControllerAuthority(
        ready=lambda: safety.safe, cleanup=safety.cleanup, clock=virtual_clock
    )
    grant = authority.acquire("pro")
    key = grant["controller_key"]
    assert isinstance(key, str)
    primary = authority.attach(key, "primary", "native")
    authority.heartbeat(primary)

    for index in range(7):
        other = authority.acquire("browser")
        other_key = other["controller_key"]
        assert isinstance(other_key, str)
        if index:
            other_primary = authority.attach(other_key, "primary", "browser")
            authority.heartbeat(other_primary)
            virtual_clock.advance(index / 8)
        await authority.release(other_key)
        trace = decode_controller_heartbeat_trace(authority.status(key=key))
        assert trace is not None
        assert trace["active"] is not None
        assert trace["active"]["handled_heartbeat_gaps_ms"] == []
        assert trace["recent_lapses"][-1]["last_heartbeat_age_ms"] == (
            index * 125 if index else None
        )

    assert [lapse["last_heartbeat_age_ms"] for lapse in trace["recent_lapses"]] == [
        250,
        375,
        500,
        625,
        750,
    ]
    await authority.release(key)


def test_heartbeat_trace_reader_accepts_older_status_and_future_fields() -> None:
    published: ControllerStatus = Safety().authority().status()
    older = dict(published)
    del older["heartbeat_trace"]
    assert decode_controller_heartbeat_trace(older) is None
    trace: ControllerHeartbeatTrace = {
        "active": None,
        "recent_lapses": [
            {
                "generation": 0,
                "handled_heartbeat_gaps_ms": [],
                "last_heartbeat_age_ms": None,
                "reason": "future_reason",
            },
        ],
    }
    document = {
        **published,
        "future_status_field": 1,
        "heartbeat_trace": {
            **trace,
            "future_trace_field": 2,
            "recent_lapses": [
                {**trace["recent_lapses"][0], "future_lapse_field": 3},
            ],
        },
    }
    assert decode_controller_heartbeat_trace(document) == trace


async def test_expiry_fences_immediately_before_cleanup_and_takeback_waits() -> None:
    safety = Safety()
    authority = safety.authority()
    local = authority.capture()
    await authority.set_mode("remote")
    with pytest.raises(ControllerError):
        authority.validate(local)
    grant = authority.acquire("browser")
    ticket = authority.attach(grant["controller_key"], "primary", "tab")
    safety.cleanup_release.clear()
    safety.now += 6
    with pytest.raises(ControllerError, match="controller_invalid"):
        authority.validate(ticket)
    await asyncio.wait_for(safety.cleanup_started.wait(), 2)
    assert authority.status()["state"] == "revoking"
    with pytest.raises(ControllerError, match="controller_busy"):
        authority.acquire("browser")
    takeback = asyncio.create_task(authority.set_mode("local"))
    await asyncio.sleep(0)
    assert not takeback.done()
    assert authority.status()["mode"] == "remote"
    safety.safe = False
    safety.cleanup_release.set()
    with pytest.raises(ControllerError, match="controller_not_ready"):
        await takeback
    assert authority.status()["state"] == "blocked"
    assert authority.status()["mode"] == "remote"
    safety.safe = True
    await authority.set_mode("local")
    assert authority.status()["mode"] == "local"
    assert safety.cleanups == 1


async def test_old_detach_cannot_revoke_new_generation_and_no_replay() -> None:
    safety = Safety()
    authority = safety.authority()
    await authority.set_mode("remote")
    old = authority.acquire("browser")
    ticket = authority.attach(old["controller_key"], "primary", "old-tab")
    await authority.release(old["controller_key"])
    fresh = authority.acquire("browser")
    new_ticket = authority.attach(fresh["controller_key"], "primary", "new-tab")
    assert fresh["generation"] > old["generation"]
    assert fresh["controller_key"] != old["controller_key"]
    authority.detach(ticket)
    authority.validate(new_ticket)
    for operation in (
        lambda: authority.validate(ticket),
        lambda: authority.heartbeat(ticket),
    ):
        with pytest.raises(ControllerError):
            operation()
    await authority.release(fresh["controller_key"])


async def test_primary_loss_closes_group_and_provider_revocation_is_retained() -> None:
    safety = Safety()
    authority = safety.authority()
    await authority.set_mode("remote")
    grant = authority.acquire("pro")
    primary = authority.attach(grant["controller_key"], "primary", "native")
    auxiliary = authority.attach(grant["controller_key"], "auxiliary", "frontend")
    closed = []
    authority.add_channel(auxiliary, lambda: closed.append("frontend"))
    authority.detach(primary)
    with pytest.raises(ControllerError):
        authority.validate(auxiliary)
    await authority.settle()
    assert closed == ["frontend"]
    assert safety.cleanups == 1
    grant = authority.acquire("browser")
    authority.revoke()
    await authority.settle()
    with pytest.raises(ControllerError):
        authority.attach(grant["controller_key"], "primary", "late")


async def test_release_cancellation_retains_cleanup_and_auxiliary_cannot_claim_primary() -> (
    None
):
    safety = Safety()
    authority = safety.authority()
    await authority.set_mode("remote")
    grant = authority.acquire("pro")
    with pytest.raises(ControllerError, match="controller_primary_required"):
        authority.attach(grant["controller_key"], "auxiliary", "early")
    safety.cleanup_release.clear()
    request = asyncio.create_task(authority.release(grant["controller_key"]))
    await asyncio.wait_for(safety.cleanup_started.wait(), 2)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert authority.status()["state"] == "revoking"
    safety.cleanup_release.set()
    await authority.settle()
    assert authority.status()["state"] == "idle"
    assert safety.cleanups == 1


async def test_arm_and_acquire_fail_closed_with_unsafe_radio() -> None:
    safety = Safety()
    authority = safety.authority()
    safety.safe = False
    with pytest.raises(ControllerError, match="controller_not_ready"):
        await authority.set_mode("remote")
    assert authority.status()["mode"] == "local"
    safety.safe = True
    await authority.set_mode("remote")
    safety.safe = False
    with pytest.raises(ControllerError, match="controller_not_ready"):
        authority.acquire("browser")


@pytest.mark.timeout(5)
@pytest.mark.parametrize("read_status", [False, True])
async def test_blocked_grant_recovers_when_readiness_settles(
    virtual_clock: VirtualClock, read_status: bool
) -> None:
    safety = Safety()
    authority = ControllerAuthority(
        ready=lambda: safety.safe, cleanup=safety.cleanup, clock=virtual_clock
    )
    await authority.set_mode("remote")
    old = authority.acquire("pro")
    ticket = authority.attach(old["controller_key"], "primary", "old")
    try:
        safety.safe = False
        authority.detach(ticket)
        await authority.settle()
        blocked = authority.status()
        assert blocked["state"] == "blocked"
        for _ in range(2):
            assert authority.status()["state"] == "blocked"
            with pytest.raises(
                ControllerError, match="controller_not_ready"
            ) as refused:
                authority.acquire("pro")
            assert refused.value.status == 503

        safety.safe = True
        if read_status:
            recovered = authority.status()
            assert recovered["state"] == "idle"
            assert recovered["generation"] == blocked["generation"]
            assert recovered["remaining_ms"] == 0
        fresh = authority.acquire("pro")
        assert fresh["generation"] > old["generation"]
        assert fresh["controller_key"] != old["controller_key"]
        assert authority.status()["state"] == "held"
        with pytest.raises(ControllerError, match="controller_invalid"):
            authority.credential(old["controller_key"])
        with pytest.raises(ControllerError, match="controller_invalid"):
            authority.validate(ticket)
        assert safety.cleanups == 1
    finally:
        safety.safe = True
        authority.revoke()
        await authority.settle()


@pytest.mark.timeout(5)
@pytest.mark.parametrize("ready_at_settlement", [False, True])
async def test_readiness_flip_during_revoking_cannot_admit_a_grant(
    virtual_clock: VirtualClock, ready_at_settlement: bool
) -> None:
    safety = Safety()
    authority = ControllerAuthority(
        ready=lambda: safety.safe, cleanup=safety.cleanup, clock=virtual_clock
    )
    await authority.set_mode("remote")
    grant = authority.acquire("pro")
    ticket = authority.attach(grant["controller_key"], "primary", "old")
    safety.safe = False
    safety.cleanup_release.clear()
    authority.revoke()
    try:
        await safety.cleanup_started.wait()
        safety.safe = True
        assert authority.status()["state"] == "revoking"
        with pytest.raises(ControllerError, match="controller_busy") as refused:
            authority.acquire("pro")
        assert refused.value.status == 409
        with pytest.raises(ControllerError, match="controller_invalid"):
            authority.validate(ticket)
        safety.safe = ready_at_settlement
        safety.cleanup_release.set()
        await authority.settle()
        assert authority.status()["state"] == (
            "idle" if ready_at_settlement else "blocked"
        )
        assert safety.cleanups == 1
        if not ready_at_settlement:
            with pytest.raises(
                ControllerError, match="controller_not_ready"
            ) as refused:
                authority.acquire("pro")
            assert refused.value.status == 503
    finally:
        safety.cleanup_release.set()
        await authority.settle()


async def test_queue_captures_currency_even_when_local_and_safe_off_survives() -> None:
    safety = Safety()
    authority = safety.authority()
    queue = CommandQueue()
    queue.bind_controller(authority)
    local = queue.put_ordered(SetFreq(100))
    await authority.set_mode("remote")
    grant = authority.acquire("browser")
    ticket = authority.attach(grant["controller_key"], "primary", "tab")
    with pytest.raises(ControllerError):
        queue.put(SetFreq(200))
    with authority.bind(ticket):
        remote = queue.put_ordered(SetFreq(300))
    off = queue.put_ordered(PttOff())
    currency = dict(
        now=safety.now,
        provider_generation=None,
        connection_generation=None,
        session_is_live=lambda _: True,
    )
    with pytest.raises(ControllerError):
        validate_command_queue_entry_currency(local, **currency)
    validate_command_queue_entry_currency(remote, **currency)
    authority.revoke()
    with pytest.raises(ControllerError):
        validate_command_queue_entry_currency(remote, **currency)
    validate_command_queue_entry_currency(off, **currency)
    await authority.settle()


async def test_managed_positive_admission_requires_current_matching_owner() -> None:
    safety = Safety()
    authority = safety.authority()
    managed, _, _, _, _, lane = managed_authority()
    managed.bind_controller(authority)
    try:
        await authority.set_mode("remote")
        grant = authority.acquire("pro")
        ticket = authority.attach(grant["controller_key"], "primary", "native")
        with pytest.raises(ControllerError):
            managed.start_ptt_submission(True, "host-local")
        with authority.bind(ticket):
            with pytest.raises(ControllerError, match="controller_tx_unsupported"):
                managed.start_transmit_on_submission()
            with pytest.raises(ControllerError, match="controller_tx_unsupported"):
                managed.start_ptt_submission(True, "other-owner")
            ready = asyncio.get_running_loop().create_future()
            pending = managed.start_ptt_submission(True, "native", ready=ready)
        authority.revoke()
        ready.set_result(None)
        with pytest.raises(ControllerError):
            await pending
        assert lane.effects == []
        receipt = await managed.submit_force_off()
        await receipt.wait_settlement()
        assert lane.effects[-1].operation is ActuationOperation.FORCE_RECEIVE
    finally:
        await authority.settle()
        await managed.close()


async def test_revocation_invalidates_positive_provider_write_guard_before_cleanup() -> (
    None
):
    safety = Safety()
    authority = safety.authority()
    managed, _, _, _, _, lane = managed_authority()
    managed.bind_controller(authority)
    gate = lane.block_next()
    try:
        await authority.set_mode("remote")
        grant = authority.acquire("browser")
        ticket = authority.attach(grant["controller_key"], "primary", "tab")
        with authority.bind(ticket):
            pending = managed.start_ptt_submission(True, "tab")
        receipt = await pending
        await asyncio.wait_for(lane.started.get(), 2)
        assert lane.guards[0]() is True
        auxiliary = authority.attach(grant["controller_key"], "auxiliary", "other")
        with authority.bind(auxiliary):
            rejected = await managed.start_ptt_submission(True, "other")
        assert rejected.outcome is ManagedTxOutcome.REJECTED
        await rejected.wait_settlement()
        assert lane.guards[0]() is True
        safety.cleanup_release.clear()
        authority.revoke()
        assert lane.guards[0]() is False
        gate.set()
        await receipt.wait_settlement()
    finally:
        gate.set()
        safety.cleanup_release.set()
        await authority.settle()
        off = await managed.submit_force_off()
        await off.wait_settlement()
        await managed.close()
