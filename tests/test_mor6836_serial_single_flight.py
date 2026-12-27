"""MOR-6836: one serial recovery at a time, owned by the session lifecycle.

Field event: after a USB serial port vanished and came back, two callers — the
serial watchdog and a command waiter's fast reconnect — each ran the serial
``soft_reconnect`` on their own and opened the port six times within 0.48 s.

The port reopen + identity gate is now the recovery mechanism
``CoreRadioSessionLifecycle`` runs under its one recovery slot: a caller that
finds a recovery in flight joins it and gets its outcome — while it opens the
port and while its identity gate checks alike; a joiner's cancellation never
reaches the run.  The owner's stop is one shared teardown in the serial base:
overlapping ``disconnect()`` calls await the one teardown task, a recovery
is admitted while it runs (a managed TX shutdown that still owes its
release gets the restored port for the TX OFF), the in-flight run is ended
and drained before the port is torn down, its live callers get that error
rather than a ``CancelledError`` they would read as their own shutdown, and
a cancellation of ``disconnect()`` — a second one too — never skips the
physical close: it is held back everywhere in the teardown but its two
steps built to take it (the managed TX release, the pump join), where it
is handed over as before.  The policy
ladder (``soft_reconnect``) keeps its behaviour: a cancelled coalesced
caller still cancels the shared run.  These tests drive the real serial
radio and the real lifecycle on the existing fake link, on the virtual
clock only.

Most tests here fail on the old code: each caller reopened the port on its
own (the open count), a disconnect left a shared run opening the port after
it or admitted a fresh one mid-teardown, a cancelled caller stopped the
joined watchdog for good, a caller at a checking gate returned instead of
joining, and the identity-hold warning said nothing about why the link went
silent.  The ladder test pins behaviour older than this change.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

import pytest

from rigplane.backends._icom_serial_base import (
    _IcomSerialRadioBase,
    _SerialSessionMechanism,
)
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.core.exceptions import ConnectionError
from rigplane.core.radio_protocol import RadioIdentityStatus
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.runtime.session_lifecycle import LifecycleState
from rigplane.testing.timing import VirtualClock
from test_icom7610_serial_radio import (
    _FakeSerialCivLink,
    _GateSerialLink,
    _connect_driven,
    _disconnect_driven,
    _gate_radio,
    _pin_time_to_clock,
)
from test_session_lifecycle import make_lifecycle


class _HoldingSerialLink(_GateSerialLink):
    """A fake link whose next port open waits for the test.

    ``hold_opens`` parks the port open of the next recovery(s) on
    ``open_entered`` / ``open_release``, so a recovery stays in flight while
    other callers arrive.  ``opens`` counts every open at entry, blocked or
    not: the initial connect is the first.
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        self.hold_opens = False
        self.opens = 0
        self.open_entered = asyncio.Event()
        self.open_release = asyncio.Event()

    async def connect(self) -> None:
        self.opens += 1
        if self.hold_opens:
            self.open_entered.set()
            await self.open_release.wait()
        await super().connect()


class _IdentityGate:
    """Parks the identity gate's read until the test releases it.

    Installed after the initial connect, so ``reads`` counts the identity
    gates of recoveries only — the one ``19 00`` read per port reopen.
    ``error`` makes the released read fail instead of answering.
    ``slow_unwind`` makes a cancelled read take a while to unwind (it sets
    ``unwinding`` and waits for ``unwind_release``) before the cancellation
    goes on.
    """

    def __init__(self, radio: _IcomSerialRadioBase) -> None:
        self.reads = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.error: Exception | None = None
        self.slow_unwind = False
        self.unwinding = asyncio.Event()
        self.unwind_release = asyncio.Event()
        radio._read_serial_identity_payload = self._read  # type: ignore[method-assign]

    async def _read(self) -> bytes | None:
        self.reads += 1
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            if self.slow_unwind:
                self.unwinding.set()
                await self.unwind_release.wait()
            raise
        if self.error is not None:
            raise self.error
        return b"\x94"


def _vanish(link: _HoldingSerialLink) -> None:
    """The port vanished, and its return is slow to open."""
    link.ready = False
    link.healthy = False
    link.hold_opens = True


async def _settled(clock: VirtualClock) -> None:
    """Let every ready callback run; no virtual time passes."""
    await clock.elapse(0.0)


async def _until(
    clock: VirtualClock,
    condition: Callable[[], object],
    description: str,
) -> None:
    await clock.elapse_until(condition, limit=2.0, description=description)


# ---------------------------------------------------------------------------
# The owner: the lifecycle's slot, driven on its own (real lifecycle, the
# queued-outcome fake mechanism of tests/test_session_lifecycle.py)
# ---------------------------------------------------------------------------


async def test_soft_reconnect_once_shares_one_attempt_and_its_outcome(
    virtual_clock: VirtualClock,
) -> None:
    """One attempt for every caller, and each gets that attempt's own error.

    Nothing of the policy ladder runs: no attempt count, no release, no
    state event — the link's own watchdog retries.
    """
    lc, mech, events = make_lifecycle()
    entered = asyncio.Event()
    release = asyncio.Event()
    attempts = 0

    async def attempt() -> None:
        nonlocal attempts
        attempts += 1
        entered.set()
        await release.wait()
        raise ConnectionError("port still gone")

    mech.soft_reconnect_once = attempt  # type: ignore[method-assign]
    first = asyncio.ensure_future(lc.soft_reconnect_once())
    second = asyncio.ensure_future(lc.soft_reconnect_once())
    try:
        await _until(virtual_clock, entered.is_set, "the one attempt to start")
        await _settled(virtual_clock)
        assert attempts == 1
        assert len(lc._recovery_waiters) == 2
        release.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        assert all(isinstance(outcome, ConnectionError) for outcome in outcomes)
        assert str(outcomes[0]) == "port still gone"
        assert outcomes[1] is outcomes[0]
        assert attempts == 1
        assert lc.state is LifecycleState.DISCONNECTED
        assert mech.release_calls == 0
        assert events == []
        assert lc._recover_task is None
        assert lc._recovery_waiters == {}
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)


async def test_cancelled_joiner_does_not_cancel_the_shared_recovery(
    virtual_clock: VirtualClock,
) -> None:
    """A cancelled joiner leaves the run to the caller that started it.

    The serial watchdog must not lose an attempt in flight because another
    caller gave up: the joiner's cancellation ends only the joiner.  Before,
    it was forwarded through the joiner's await and killed the shared run,
    and the caller that started it saw a foreign ``CancelledError``.
    """
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    release = asyncio.Event()
    attempts = 0

    async def parked_once() -> None:
        nonlocal attempts
        attempts += 1
        await release.wait()

    mech.soft_reconnect_once = parked_once  # type: ignore[method-assign]
    first = asyncio.ensure_future(lc.soft_reconnect_once())
    second = asyncio.ensure_future(lc.soft_reconnect_once())
    try:
        await _until(
            virtual_clock, lambda: len(lc._recovery_waiters) == 2, "both callers"
        )
        recovery = lc._recover_task
        assert recovery is not None

        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        await _settled(virtual_clock)

        assert attempts == 1
        assert not recovery.done()
        assert recovery.cancelling() == 0
        assert not first.done()
        assert lc.state is LifecycleState.CONNECTED
        assert lc._recovery_waiters == {first: recovery}

        release.set()
        await _until(virtual_clock, first.done, "the recovery to finish")
        await first
        assert lc.state is LifecycleState.CONNECTED
        assert attempts == 1
        assert lc._recover_task is None
        assert lc._recovery_waiters == {}
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await lc.disconnect()


async def test_cancelled_driver_hands_its_joiner_an_error_not_a_cancel(
    virtual_clock: VirtualClock,
) -> None:
    """A joiner outlives the cancellation of the caller that started the run.

    Cancelling that caller ends the run (it awaits the run itself).  A joiner
    that was not itself cancelled gets a recoverable error, as for a
    superseded run: the run's ``CancelledError`` would read as the joiner's
    own shutdown, and the serial watchdog would stop retrying for good.
    """
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    release = asyncio.Event()

    async def parked_once() -> None:
        await release.wait()

    mech.soft_reconnect_once = parked_once  # type: ignore[method-assign]
    first = asyncio.ensure_future(lc.soft_reconnect_once())
    second = asyncio.ensure_future(lc.soft_reconnect_once())
    try:
        await _until(
            virtual_clock, lambda: len(lc._recovery_waiters) == 2, "both callers"
        )
        recovery = lc._recover_task
        assert recovery is not None

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert recovery.cancelled()
        with pytest.raises(ConnectionError) as caught:
            await second
        assert str(caught.value) == "session recovery was cancelled"
        assert lc._recover_task is None
        assert lc._recovery_waiters == {}
        # Nothing of the policy ladder ran: no release, no state event.
        assert lc.state is LifecycleState.CONNECTED
        assert mech.release_calls == 0
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await lc.disconnect()


async def test_cancelled_ladder_caller_ends_the_shared_run_as_before(
    virtual_clock: VirtualClock,
) -> None:
    """The policy ladder is unchanged: a cancelled coalesced caller cancels
    the shared run, and the caller that started it sees the cancel too."""
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    release = asyncio.Event()

    async def parked_once() -> None:
        await release.wait()

    mech.soft_reconnect_once = parked_once  # type: ignore[method-assign]
    first = asyncio.ensure_future(lc.soft_reconnect())
    second = asyncio.ensure_future(lc.soft_reconnect())
    try:
        await _until(
            virtual_clock, lambda: len(lc._recovery_waiters) == 2, "both callers"
        )
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        with pytest.raises(asyncio.CancelledError):
            await first
        assert lc._recover_task is None
        assert lc._recovery_waiters == {}
    finally:
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await lc.disconnect()


async def test_stop_recovery_hands_live_callers_an_error(
    virtual_clock: VirtualClock,
) -> None:
    """An external stop ends the run; a live caller gets an error, not a cancel.

    Nobody's cancellation reaches this run but its driver's, so the owner's
    teardown ends it through ``stop_recovery()``.  The driver and a joiner
    that were not cancelled get a recoverable ``ConnectionError`` — a
    ``CancelledError`` would read as their own shutdown — and only a caller
    that was itself cancelled keeps ``CancelledError``.
    """
    lc, mech, _events = make_lifecycle()
    mech.queue_ok()
    await lc.connect()
    release = asyncio.Event()

    async def parked_once() -> None:
        await release.wait()

    mech.soft_reconnect_once = parked_once  # type: ignore[method-assign]
    first = asyncio.ensure_future(lc.soft_reconnect_once())
    second = asyncio.ensure_future(lc.soft_reconnect_once())
    third = asyncio.ensure_future(lc.soft_reconnect_once())
    try:
        await _until(
            virtual_clock, lambda: len(lc._recovery_waiters) == 3, "all callers"
        )
        recovery = lc._recover_task
        assert recovery is not None

        # A caller cancelled by its own side keeps its own cancel.
        third.cancel()
        with pytest.raises(asyncio.CancelledError):
            await third
        assert not recovery.done()

        await lc.stop_recovery()
        assert recovery.cancelled()
        for caller in (first, second):
            assert not caller.cancelled()
            with pytest.raises(ConnectionError) as caught:
                await caller
            assert str(caught.value) == "session recovery was cancelled"
        assert lc._recover_task is None
        assert lc._recovery_waiters == {}
        # Nothing of the policy ladder ran: no release, no state event.
        assert lc.state is LifecycleState.CONNECTED
        assert mech.release_calls == 0
    finally:
        release.set()
        await asyncio.gather(first, second, third, return_exceptions=True)
        await lc.disconnect()


async def test_stop_recovery_is_a_no_op_without_a_run() -> None:
    lc, mech, events = make_lifecycle()
    await lc.stop_recovery()
    assert lc.state is LifecycleState.DISCONNECTED
    assert mech.soft_reconnect_calls == 0
    assert events == []


# ---------------------------------------------------------------------------
# The serial base: the port reopen + identity gate under that slot
# ---------------------------------------------------------------------------


def test_serial_radio_hands_the_lifecycle_its_port_reopen() -> None:
    radio = Ic7300SerialRadio(
        device="/dev/ttyUSB0",
        civ_link=_FakeSerialCivLink(),
        _enumerate_serial_ports_fn=lambda: [],
    )
    assert isinstance(radio._session_mechanism, _SerialSessionMechanism)
    assert radio._session_lifecycle._mech is radio._session_mechanism


@pytest.mark.timeout(30)
async def test_two_soft_reconnects_open_the_port_once_and_gate_once(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two callers at once: one port open, one identity gate, one link."""
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()  # only the two callers act
    gate = _IdentityGate(radio)
    _vanish(link)

    first = asyncio.create_task(radio.soft_reconnect())
    second = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        epoch = radio._civ_epoch
        recovery = radio._session_lifecycle._recover_task
        # The second caller found the recovery in flight and joined it: no
        # second open, no retired generation, and it waits for the outcome.
        assert recovery is not None
        assert link.opens == 2  # the initial connect + this recovery's reopen
        assert not second.done()
        assert radio._session_lifecycle._recovery_waiters.get(second) is recovery
        assert radio._session_lifecycle._recovery_waiters.get(first) is recovery
        assert radio._civ_epoch == epoch
        assert radio.conn_state is RadioConnectionState.RECONNECTING

        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        assert link.opens == 2
        assert gate.reads == 1
        assert not first.done() and not second.done()

        gate.release.set()
        await _until(virtual_clock, first.done, "the first caller to return")
        await _until(virtual_clock, second.done, "the second caller to return")
        await first
        await second
        assert radio.connected
        assert radio.conn_state is RadioConnectionState.CONNECTED
        assert link.opens == 2
        assert gate.reads == 1
        assert radio.serial_reconnects_total == 1
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
    finally:
        link.open_release.set()
        gate.release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("gate_fails", [False, True])
async def test_caller_at_the_identity_gate_joins_the_recovery(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    gate_fails: bool,
) -> None:
    """A caller that arrives while the recovery's gate is CHECKING joins it.

    The gate's ``checking`` used to send the new caller through the no-op
    branch (MOR-3064: the identity phase owns the open link), so it
    returned as if the link were fine while the recovery was still asking
    ``19 00``.  It now waits for that recovery and gets its result — the
    recovered link, or the attempt's own error.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    gate = _IdentityGate(radio)
    gate.error = OSError("write failed: device unplugged") if gate_fails else None
    _vanish(link)

    first = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        identity = radio.connection_identity
        assert identity is not None
        assert identity.status is RadioIdentityStatus.CHECKING
        recovery = radio._session_lifecycle._recover_task
        assert recovery is not None

        second = asyncio.create_task(radio.soft_reconnect())
        await _settled(virtual_clock)
        assert not second.done(), "the caller at the checking gate returned"
        assert radio._session_lifecycle._recovery_waiters.get(second) is recovery

        gate.release.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        assert link.opens == 2
        assert gate.reads == 1
        if gate_fails:
            assert all(isinstance(outcome, ConnectionError) for outcome in outcomes)
            assert outcomes[1] is outcomes[0]
            assert isinstance(outcomes[0].__cause__, OSError)
            assert radio.conn_state is RadioConnectionState.RECONNECTING
        else:
            assert outcomes == [None, None]
            assert radio.connected
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
    finally:
        link.open_release.set()
        gate.release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_watchdog_tick_joins_a_command_waiters_recovery(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The field event: the watchdog ticks while a waiter's kick is opening.

    A command waiter's fast reconnect (``_civ_rx``) starts the recovery; the
    running serial watchdog finds it in flight and joins it instead of
    opening the port a second time.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)  # the watchdog stays running
    watchdog = radio._civ_data_watchdog_task
    assert watchdog is not None
    gate = _IdentityGate(radio)
    _vanish(link)

    kick = radio._civ_runtime._get_or_start_fast_reconnect_task()
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        assert link.opens == 2

        # Past several watchdog ticks: the first one joins, the loop waits.
        await virtual_clock.elapse(radio._SERIAL_WATCHDOG_INTERVAL_S * 5)
        assert link.opens == 2
        recovery = radio._session_lifecycle._recover_task
        assert recovery is not None
        assert radio._session_lifecycle._recovery_waiters.get(watchdog) is recovery
        assert radio._session_lifecycle._recovery_waiters.get(kick) is recovery
        assert not watchdog.done() and not kick.done()

        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        assert gate.reads == 1
        gate.release.set()
        await _until(virtual_clock, kick.done, "the kicked recovery to finish")
        assert kick.result() is None
        assert radio.connected
        assert link.opens == 2
        assert gate.reads == 1
        assert not watchdog.done()
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
    finally:
        link.open_release.set()
        gate.release.set()
        await asyncio.gather(kick, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_cancelled_joiner_leaves_the_serial_recovery_running(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a joiner neither aborts the recovery nor retires its link."""
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    gate = _IdentityGate(radio)
    _vanish(link)

    first = asyncio.create_task(radio.soft_reconnect())
    joiner = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        await _settled(virtual_clock)
        assert link.opens == 2
        recovery = radio._session_lifecycle._recover_task
        assert recovery is not None

        joiner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await joiner
        await _settled(virtual_clock)

        assert link.opens == 2
        assert not recovery.done()
        assert recovery.cancelling() == 0
        assert not first.done()
        assert radio._session_lifecycle.recovery_in_flight()
        assert radio._session_lifecycle._recovery_waiters == {first: recovery}
        assert radio.conn_state is RadioConnectionState.RECONNECTING

        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        gate.release.set()
        await _until(virtual_clock, first.done, "the recovery to finish")
        await first
        assert radio.connected
        assert link.opens == 2
        assert gate.reads == 1
    finally:
        link.open_release.set()
        gate.release.set()
        await asyncio.gather(first, joiner, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_disconnect_during_the_shared_recovery_is_not_undone(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner disconnects while two callers wait on one recovery.

    The disconnect ends the run on purpose and waits for it before the
    teardown: both callers — cancelled by nobody — get a connection error
    for it, never a ``CancelledError`` they would read as their own
    shutdown; the port the run had opened is closed, the late identity
    answer lands on nothing, and nothing latches CONNECTED again.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    gate = _IdentityGate(radio)
    _vanish(link)

    owner_call = asyncio.create_task(radio.soft_reconnect())
    joiner = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        await _settled(virtual_clock)
        assert link.opens == 2
        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        assert gate.reads == 1
        assert link.connected

        await _disconnect_driven(radio, virtual_clock)
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        # The run ended inside disconnect(): neither caller is left waiting.
        assert owner_call.done() and joiner.done()
        for caller in (owner_call, joiner):
            assert not caller.cancelled()
            with pytest.raises(ConnectionError):
                caller.result()
        assert not link.connected

        gate.release.set()  # nothing is left to answer
        await _settled(virtual_clock)

        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert not radio.connected
        assert radio._civ_transport is None
        assert radio.connection_identity is None
        assert radio._serial_identity_reread_task is None
        assert not radio._serial_identity_gate_running
        assert radio._serial_identity_answer_epoch is None
        assert link.opens == 2
        assert gate.reads == 1
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
    finally:
        link.open_release.set()
        gate.release.set()
        await asyncio.gather(owner_call, joiner, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_disconnect_ends_a_recovery_waiting_for_the_port_open(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner disconnects while a shared recovery waits for the port.

    The field shape of the leak: a command waiter's kick started the
    recovery and the running watchdog joined it.  Stopping the watchdog used
    to leave the run alive — it was only a joiner — and nothing else stopped
    it: ``disconnect()`` tore the link down and returned, the late open then
    installed a writer, and the retired attempt's epoch check threw that
    writer away without closing it.  The port stayed open after
    ``disconnect()``.  Now the disconnect ends the run and waits for it
    before the teardown: the open is cancelled and no writer is installed.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)  # the watchdog stays running
    watchdog = radio._civ_data_watchdog_task
    assert watchdog is not None
    _vanish(link)

    kick = radio._civ_runtime._get_or_start_fast_reconnect_task()
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        # Past several watchdog ticks: the first one joins the kick's run.
        await virtual_clock.elapse(radio._SERIAL_WATCHDOG_INTERVAL_S * 5)
        assert link.opens == 2
        recovery = radio._session_lifecycle._recover_task
        assert recovery is not None
        assert radio._session_lifecycle._recovery_waiters.get(watchdog) is recovery
        assert radio._session_lifecycle._recovery_waiters.get(kick) is recovery

        await _disconnect_driven(radio, virtual_clock)
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        # The watchdog's stop did not reach the run; the owner's did, and
        # disconnect() waited for it before tearing the link down.
        assert watchdog.done()
        assert recovery.cancelled(), "the shared run outlived disconnect()"
        assert not kick.cancelled()
        with pytest.raises(ConnectionError):
            kick.result()
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
        assert not link.connected

        # The port "comes back" after the disconnect: the cancelled open
        # resumes nothing, so no writer is installed and no port stays open.
        link.open_release.set()
        await virtual_clock.elapse(radio._SERIAL_WATCHDOG_INTERVAL_S * 5)
        assert link.opens == 2
        assert not link.connected, "a port opened after disconnect() returned"
        assert not link.ready
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert not radio.connected
    finally:
        link.open_release.set()
        await asyncio.gather(kick, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_recovery_is_admitted_during_the_teardown(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovery asked for during the owner's teardown is admitted.

    A managed TX shutdown may already be running when this disconnect
    arrives (the first SIGTERM started it, the web server still serves),
    with USB briefly gone and the radio still keyed: that shutdown can
    only send its TX OFF once the watchdog gets the port back.  The
    teardown therefore does not refuse the recovery — it starts, under
    the one recovery slot — where the old ban made every watchdog attempt
    fail until the release window had closed.  Here the run is stopped
    again before the teardown finishes, and ``connect()`` afterwards
    works normally.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()  # only the late caller acts
    _vanish(link)  # a reopen here parks with its open pending
    in_cleanup = asyncio.Event()
    cleanup_release = asyncio.Event()
    real_cleanup = radio._stop_serial_audio_driver

    async def _held_audio_cleanup() -> None:
        in_cleanup.set()
        await cleanup_release.wait()
        await real_cleanup()

    radio._stop_serial_audio_driver = _held_audio_cleanup  # type: ignore[method-assign]

    disconnect_task = asyncio.create_task(radio.disconnect())
    recovery: asyncio.Task[None] | None = None
    try:
        await _until(virtual_clock, in_cleanup.is_set, "the teardown's audio cleanup")
        assert radio._civ_transport is not None  # the old shim is still live

        recovery = asyncio.create_task(radio.soft_reconnect())
        await _until(virtual_clock, link.open_entered.is_set, "the recovery's open")
        assert not recovery.done(), "the teardown refused the recovery"
        assert radio._session_lifecycle.recovery_in_flight()
        assert link.opens == 2  # the initial connect + this recovery's reopen

        # End the run again; the teardown then finishes on its own.
        await radio._session_lifecycle.stop_recovery()
        with pytest.raises(ConnectionError):
            await recovery
        assert radio._session_lifecycle._recover_task is None

        cleanup_release.set()
        await virtual_clock.elapse_until(
            disconnect_task.done, limit=5.0, description="the disconnect to finish"
        )
        await disconnect_task
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert not link.connected
        assert radio._serial_teardown_task is None

        # The stop is over: connect() works normally.
        link.hold_opens = False
        await _connect_driven(radio, virtual_clock)
        assert radio.connected
        assert link.opens == 3
    finally:
        cleanup_release.set()
        link.open_release.set()
        link.hold_opens = False
        await asyncio.gather(disconnect_task, return_exceptions=True)
        if recovery is not None:
            await asyncio.gather(recovery, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_overlapping_disconnects_await_one_teardown(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two ``disconnect()`` calls at once run one teardown, not two.

    Both callers await the same teardown task: the second call creates
    nothing of its own, so its completion cannot lift anything while the
    first teardown still runs, and the audio cleanup — the teardown body
    — runs once.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    in_cleanup = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanups = 0
    real_cleanup = radio._stop_serial_audio_driver

    async def _held_audio_cleanup() -> None:
        nonlocal cleanups
        cleanups += 1
        in_cleanup.set()
        await cleanup_release.wait()
        await real_cleanup()

    radio._stop_serial_audio_driver = _held_audio_cleanup  # type: ignore[method-assign]

    first = asyncio.create_task(radio.disconnect())
    second: asyncio.Task[None] | None = None
    try:
        await _until(virtual_clock, in_cleanup.is_set, "the teardown's audio cleanup")
        teardown = radio._serial_teardown_task
        assert teardown is not None

        second = asyncio.create_task(radio.disconnect())
        await _settled(virtual_clock)
        assert radio._serial_teardown_task is teardown
        assert cleanups == 1
        assert not first.done() and not second.done()

        cleanup_release.set()
        await virtual_clock.elapse_until(
            lambda: first.done() and second.done(),
            limit=5.0,
            description="both disconnects to finish",
        )
        await first
        await second
        assert cleanups == 1
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert not link.connected
        assert radio._serial_teardown_task is None
    finally:
        cleanup_release.set()
        await asyncio.gather(first, return_exceptions=True)
        if second is not None:
            await asyncio.gather(second, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_cancelled_disconnect_still_closes_the_port(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling ``disconnect()`` while it drains a recovery skips no close.

    The teardown waits for the shared run to unwind; a cancel arriving in
    that wait used to propagate at once, and the port the run had opened
    stayed open.  The teardown now runs to the closed port first and the
    cancel goes on afterwards; the run's live caller gets a connection
    error, and ``connect()`` works normally afterwards.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    gate = _IdentityGate(radio)
    gate.slow_unwind = True
    _vanish(link)

    first = asyncio.create_task(radio.soft_reconnect())
    disconnect_task: asyncio.Task[None] | None = None
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        link.open_release.set()
        await _until(virtual_clock, gate.entered.is_set, "the identity gate")
        assert link.connected

        disconnect_task = asyncio.create_task(radio.disconnect())
        await _until(virtual_clock, gate.unwinding.is_set, "the stopped gate to unwind")
        recovery = radio._session_lifecycle._recover_task
        assert recovery is not None and recovery.cancelling()

        disconnect_task.cancel()
        await _settled(virtual_clock)
        assert not disconnect_task.done(), "the teardown was abandoned"

        gate.unwind_release.set()
        await virtual_clock.elapse_until(
            disconnect_task.done,
            limit=5.0,
            description="the cancelled disconnect to finish its teardown",
        )
        with pytest.raises(asyncio.CancelledError):
            await disconnect_task
        assert not link.connected, "a cancelled disconnect() left the port open"
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert radio._civ_transport is None
        assert not radio.connected
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
        with pytest.raises(ConnectionError):
            await first
        assert not first.cancelled()

        link.hold_opens = False
        gate.release.set()
        await _connect_driven(radio, virtual_clock)
        assert radio.connected
        assert link.opens == 3
    finally:
        link.open_release.set()
        gate.release.set()
        gate.unwind_release.set()
        link.hold_opens = False
        await asyncio.gather(first, return_exceptions=True)
        if disconnect_task is not None:
            await asyncio.gather(disconnect_task, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_cancelled_disconnect_abandons_the_pump_join_it_reaches_later(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cancel lands before the teardown's pump join, and reaches it there.

    ``test_serial_pump_join_cancellation`` pins the cancel landing in the
    join itself.  The teardown is shielded everywhere else, so a cancel that
    lands while it is still in its audio cleanup must wait for the join and
    abandon it there, as ``stop_pump`` does for a cancelled stopper
    (MOR-2081): held until the pump lets go, it would never come — this
    pump swallowed its own cancellation — and the cancelled caller would
    hang on a close only it was waiting for.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _GateSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    await radio._civ_runtime.stop_pump()
    # The link's own teardown (the RECONNECTING branch) joins the pump.
    radio._conn_state = RadioConnectionState.RECONNECTING
    joining = asyncio.Event()
    blocked = asyncio.Event()

    async def _pump_that_swallows_its_cancel() -> None:
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            joining.set()
            await blocked.wait()

    radio._civ_rx_task = asyncio.create_task(_pump_that_swallows_its_cancel())
    in_cleanup = asyncio.Event()
    cleanup_release = asyncio.Event()
    real_cleanup = radio._stop_serial_audio_driver

    async def _held_audio_cleanup() -> None:
        in_cleanup.set()
        await cleanup_release.wait()
        await real_cleanup()

    radio._stop_serial_audio_driver = _held_audio_cleanup  # type: ignore[method-assign]

    disconnect_task = asyncio.create_task(radio.disconnect())
    try:
        await _until(virtual_clock, in_cleanup.is_set, "the teardown's audio cleanup")
        disconnect_task.cancel()
        await _settled(virtual_clock)
        assert not disconnect_task.done(), "the teardown was abandoned"

        cleanup_release.set()
        await _until(virtual_clock, joining.is_set, "the pump join")
        await _until(virtual_clock, disconnect_task.done, "the cancelled disconnect")
        with pytest.raises(asyncio.CancelledError):
            await disconnect_task
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert not link.connected
        assert radio._civ_rx_task is None
        assert radio._serial_teardown_task is None
    finally:
        blocked.set()
        cleanup_release.set()
        await asyncio.gather(disconnect_task, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_second_cancel_does_not_abandon_the_teardown(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second cancellation of ``disconnect()`` still waits for the close.

    The first cancel is held back until the teardown's pump join, as in
    ``test_cancelled_disconnect_abandons_the_pump_join_it_reaches_later``.
    A second cancel arriving in that wait used to abort it at once — the
    caller left before ``SerialSessionDriver.disconnect()`` had run.  It
    is now absorbed the same way: the caller only leaves, cancelled, once
    the port is closed.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _GateSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    await radio._civ_runtime.stop_pump()
    radio._conn_state = RadioConnectionState.RECONNECTING
    joining = asyncio.Event()
    blocked = asyncio.Event()

    async def _pump_that_swallows_its_cancel() -> None:
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            joining.set()
            await blocked.wait()

    radio._civ_rx_task = asyncio.create_task(_pump_that_swallows_its_cancel())
    in_cleanup = asyncio.Event()
    cleanup_release = asyncio.Event()
    real_cleanup = radio._stop_serial_audio_driver

    async def _held_audio_cleanup() -> None:
        in_cleanup.set()
        await cleanup_release.wait()
        await real_cleanup()

    radio._stop_serial_audio_driver = _held_audio_cleanup  # type: ignore[method-assign]

    disconnect_task = asyncio.create_task(radio.disconnect())
    try:
        await _until(virtual_clock, in_cleanup.is_set, "the teardown's audio cleanup")
        disconnect_task.cancel()
        await _settled(virtual_clock)
        assert not disconnect_task.done(), "the teardown was abandoned"

        disconnect_task.cancel()
        await _settled(virtual_clock)
        assert not disconnect_task.done(), "the second cancel abandoned the teardown"
        assert link.connected, "the port was closed before its teardown ran"

        cleanup_release.set()
        await _until(virtual_clock, joining.is_set, "the pump join")
        await _until(virtual_clock, disconnect_task.done, "the cancelled disconnect")
        with pytest.raises(asyncio.CancelledError):
            await disconnect_task
        assert radio.conn_state is RadioConnectionState.DISCONNECTED
        assert not link.connected
        assert radio._civ_rx_task is None
        assert radio._serial_teardown_task is None
    finally:
        blocked.set()
        cleanup_release.set()
        await asyncio.gather(disconnect_task, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_watchdog_joined_to_a_cancelled_caller_keeps_retrying(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled caller is not the joined watchdog's own shutdown.

    A direct ``soft_reconnect()`` call starts the recovery and the
    watchdog's next tick joins it.  Cancelling that caller ends the run — it
    awaited the run itself.  Before, the watchdog got the run's
    ``CancelledError`` out of its join and left its loop for good.  It now
    gets an error, as for a superseded run, backs off, and its next tick
    recovers the link on its own.
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)  # the watchdog stays running
    watchdog = radio._civ_data_watchdog_task
    assert watchdog is not None
    gate = _IdentityGate(radio)
    _vanish(link)

    owner_call = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        await virtual_clock.elapse(radio._SERIAL_WATCHDOG_INTERVAL_S * 5)
        recovery = radio._session_lifecycle._recover_task
        assert recovery is not None
        assert radio._session_lifecycle._recovery_waiters.get(watchdog) is recovery
        assert radio._session_lifecycle._recovery_waiters.get(owner_call) is recovery

        owner_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner_call
        await _settled(virtual_clock)
        assert recovery.cancelled()
        assert not watchdog.done(), "the watchdog left its loop on a foreign cancel"
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
        assert radio.conn_state is RadioConnectionState.RECONNECTING

        # The port is back and opens at once: after its backoff the
        # watchdog's own attempt — a second open, one identity gate — wins.
        link.hold_opens = False
        gate.release.set()

        def retry_finished() -> bool:
            lifecycle = radio._session_lifecycle
            return radio.connected and lifecycle._recover_task is None

        await virtual_clock.elapse_until(
            retry_finished, limit=5.0, description="the watchdog's own retry"
        )
        assert link.opens == 3
        assert gate.reads == 1
        assert not watchdog.done()
        assert radio._session_lifecycle._recovery_waiters == {}
    finally:
        link.open_release.set()
        gate.release.set()
        await asyncio.gather(owner_call, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


@pytest.mark.timeout(30)
async def test_failed_shared_recovery_hands_its_own_error_to_every_caller(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One failed open, the attempt's own error to each caller, state kept.

    The serial watchdog counts that error and backs off; the error is the
    attempt's own, not a policy ladder's "exhausted".
    """
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _HoldingSerialLink()
    radio = _gate_radio(link)
    await _connect_driven(radio, virtual_clock)
    await radio._stop_civ_data_watchdog()
    _vanish(link)

    first = asyncio.create_task(radio.soft_reconnect())
    second = asyncio.create_task(radio.soft_reconnect())
    try:
        await _until(virtual_clock, link.open_entered.is_set, "the port open")
        assert link.opens == 2
        link._fail_connect = OSError("device busy")
        link.open_release.set()
        outcomes = await asyncio.gather(first, second, return_exceptions=True)
        assert all(isinstance(outcome, ConnectionError) for outcome in outcomes)
        assert "Failed to reconnect serial session" in str(outcomes[0])
        assert outcomes[1] is outcomes[0]
        assert radio.conn_state is RadioConnectionState.RECONNECTING
        assert radio._session_lifecycle._recover_task is None
        assert radio._session_lifecycle._recovery_waiters == {}
    finally:
        link.open_release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _disconnect_driven(radio, virtual_clock)


# ---------------------------------------------------------------------------
# The identity-hold warning says why the link went silent
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
async def test_identity_hold_warning_says_why_the_link_went_silent(
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _pin_time_to_clock(monkeypatch, virtual_clock)
    link = _GateSerialLink(answer_identity=False)
    radio = _gate_radio(link)
    with caplog.at_level(logging.WARNING, logger="rigplane.backends._icom_serial_base"):
        await _connect_driven(radio, virtual_clock)
    holds = [
        record
        for record in caplog.records
        if "identity not accepted on" in record.getMessage()
    ]
    assert len(holds) == 1
    message = holds[0].getMessage()
    assert f"civ_gen={radio._civ_epoch} " in message
    assert f"pump_gen={radio._civ_runtime._pump_source_generation} " in message
    assert "io_failed=False" in message
    await _disconnect_driven(radio, virtual_clock)
