"""MOR-3630: the IC-705 FM transition through the production stack.

The unit tests in ``tests/test_web_runtime_helpers.py`` and
``tests/test_acquisition_scheduler.py`` seed ``"FM"`` into a store and call
helpers directly, so they pass even if the production transition never
observes the mode or never reacquires the controls. This test drives the
whole stack instead and injects no observation anywhere:

- a recorded IC-705 personality on the LAN simulator (the recorded answer
  table of ``tests/fixtures/ic705``), which also models the one radio fact
  under test: in FM it NAKs the PBT, manual-notch-width, filter-shape,
  filter-width and AGC-time reads (the bench probe,
  ``tests/fixtures/ic705/README.md``);
- the production ``IcomRadio`` over real UDP sockets, and a ``WebServer``
  started the way ``rigplane web`` starts it (its poller, freshness service
  and acquisition drain run unmodified);
- the mode changes through the real command endpoint (HTTP and WebSocket),
  and every assertion reads the delivered ``GET /api/v1/state`` payload or
  the frames the simulated radio actually received.

Only the radio and the network are fake.

Timing (MOR-4075): the stack runs on the shared virtual clock. Every module
whose ``time.monotonic`` reads stamp or compare acquisition and liveness
time — the server, the web-startup gate, the freshness/scheduler tick, the
acquisition drain, the state-store freshness clock (the scheduler's own
``_clock`` is a default ``FreshnessClock``), the CI-V request tracker, the
radio liveness check and the CI-V RX observation/refusal stamps — is scoped
to it with time-only views, so loop timers fire explicitly through the
test's own ``clock.elapse()`` steps and no sleep ever jumps the clock. One
timestamp domain: the drain's dispatch stamps, the tracker's send/window
stamps and the observation stamps the credit loop compares them against
(``may_credit`` needs dispatch at or before observation) all read the same
clock, so a reply that arrived after its send always completes its request
instead of ageing into timeout handling, and a refusal's retry window is
measured against the same clock that gated it. Deliberately outside the
virtual domain: the web poller keeps its real ``clock=`` seam default (its
seam is default-bound, and its real stamps only add re-reads and command
echoes — never scheduler credit — while its currency checks fail open
toward valid while the virtual clock runs ahead). The sim takes the clock
through its own ``clock=`` seam, so the wire-log timestamps and the test's
observation mark share one domain. Real socket I/O (UDP/TCP loopback)
lands during each step's delivery window and elapse settle. No wall-clock
sleep, no raised timeout, no retry: every wait is a delivery-then-elapse
loop with a virtual-time bound that fails loudly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest

import rigplane.core.acquisition_drain as acquisition_drain_module
import rigplane.core.acquisition_scheduler as acquisition_scheduler_module
import rigplane.core.civ as civ_module
import rigplane.core.state_store as state_store_module
import rigplane.runtime._civ_rx as civ_rx_module
import rigplane.runtime.radio as radio_module
import rigplane.web.server as server_module
import rigplane.web.web_startup as web_startup_module
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.types import Mode
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom import MockIcomRadio
from test_web_server import _http_get
from test_web_split_writes import _request
from testkit.ic705_fakes import ic705_lan_fake

# (public leaf, wire command, wire sub) of the reads the radio refuses in FM.
_FM_NAKED_READS: tuple[tuple[str, int, int], ...] = (
    ("pbtInner", 0x14, 0x07),
    ("pbtOuter", 0x14, 0x08),
    ("manualNotchWidth", 0x16, 0x57),
    ("filterShape", 0x16, 0x56),
)
_FM_NAKED_CODES = frozenset(
    (command, sub)
    for command, sub in (
        *((command, sub) for _, command, sub in _FM_NAKED_READS),
        (0x1A, 0x03),  # filter width
        (0x1A, 0x04),  # AGC time constant
    )
)
_FILTER_SHAPE_READ = (0x16, 0x56)

#: Virtual-time bounds. Same numbers as the wall-clock deadlines this file
#: used before: the production timers fire at the same virtual offsets, so
#: the slowest legitimate step (a 5 s PBT/notch-width cadence poll in
#: ``rigs/ic705.toml`` after the mode returns to USB) still fits.
_STARTUP_DEADLINE_S = 20.0
_TRANSITION_DEADLINE_S = 12.0
#: How long FM is observed for stray reads: longer than the slowest
#: contradicted cadence (5 s) plus one adaptive re-prime window (5 s).
_FM_WINDOW_S = 11.0
#: A read already handed to the CI-V queue when the mode was observed may
#: still reach the wire shortly after; later than this it is a violation.
_IN_FLIGHT_GRACE_S = 1.0
#: Bound for one blocking stack call (connect, start, command, stop) driven
#: to completion below: a bound for a stuck run, never the expected wait.
_DRIVE_BUDGET_S = 30.0
#: Elapse step that drives blocking calls and state polls. Small enough
#: that short socket timeouts (2 s) never expire mid-drive.
_DRIVE_STEP_S = 0.05
#: Real-time socket-settle window before each virtual step. In-flight
#: loopback bytes land here — loop turns, no virtual advance — so virtual
#: time never outruns kernel delivery: worst-case drift is one step per
#: window (2.5:1), far below the 40:1 margin to the shortest 2 s deadline.
_DELIVERY_QUANTUM_S = 0.02


def _scope_virtual_time(monkeypatch: pytest.MonkeyPatch, clock: VirtualClock) -> None:
    """Drive every virtual-time reader on the acquisition path from one clock.

    Time-only views (the probe pattern shared with
    ``test_web_hold_startup`` and ``test_radio_poller_coverage``):
    ``asyncio.sleep`` stays the loop's own, so every parked loop timer fires
    explicitly through the test's ``clock.elapse()`` steps below — no sleep
    ever jumps the clock forward.

    The set is the whole acquisition timestamp domain: dispatch stamps
    (drain), cadence/retry gating (scheduler, through the state-store
    ``FreshnessClock`` it default-constructs), send/window stamps (tracker),
    observation/refusal stamps (CI-V RX) and the liveness compare (radio).
    The web poller is deliberately excluded — its ``clock=`` seam is
    default-bound, so scoping its module would not move it, and its real
    stamps never reach the scheduler credit loop.
    """
    probe = SimpleNamespace(time=None, asyncio=None)
    clock.scope_to(monkeypatch, probe)
    for module in (
        server_module,
        web_startup_module,
        acquisition_scheduler_module,
        acquisition_drain_module,
        state_store_module,
        civ_module,
        radio_module,
        civ_rx_module,
    ):
        monkeypatch.setattr(module, "time", probe.time)


async def _elapse_until(
    clock: VirtualClock,
    condition: Callable[[], object],
    *,
    budget: float,
    step: float,
    description: str,
) -> None:
    """Advance ``clock`` until ``condition`` holds (MOR-4075 virtual wait).

    Delivery before deadlines: each lap first gives in-flight socket bytes
    a real-time window to land (shared :func:`await_until` — loop turns, no
    virtual advance, returns at once when delivery alone completes the
    condition), and only then advances one virtual step for the production
    timers a timeout would need. ``budget`` is a bound for a stuck run,
    never the expected wait — elapse is deterministic, so a condition the
    code will ever meet is met long before the budget.
    """
    elapsed = 0.0
    while not condition():
        if elapsed >= budget:
            pytest.fail(
                f"{description} not met after {budget}s of virtual time; "
                "something awaits an event only a further elapse or a "
                "real event could deliver"
            )
        with contextlib.suppress(AssertionError):
            await await_until(
                condition,
                timeout=_DELIVERY_QUANTUM_S,
                description=description,
            )
        if condition():
            break
        await clock.elapse(step)
        elapsed += step


async def _drive_to_completion(
    clock: VirtualClock, coro: Any, *, budget: float, description: str
) -> Any:
    """Complete one blocking stack call while virtual time advances.

    ``connect``/``start``/command/``stop`` park on loop timers (the startup
    gate, cadence gaps, settle sleeps) and the test is the only driver of
    virtual time, so run the call as a task and elapse until it is done —
    the hold-startup session-enter pattern. A call that needs no timer
    finishes in the first settle; a parked one is woken by the elapses.
    """
    task = asyncio.ensure_future(coro)
    try:
        await _elapse_until(
            clock,
            task.done,
            budget=budget,
            step=_DRIVE_STEP_S,
            description=description,
        )
    except BaseException:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        raise
    return await task


class _Ic705FmRadio(MockIcomRadio):
    """The recorded IC-705 plus its FM refusals, with a virtual-clock wire log."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        # (virtual time, command, sub) of every read the radio received
        # for a code it refuses in FM, whatever mode it was in at the time.
        self.guarded_reads: list[tuple[float, int, int]] = []

    def _dispatch_civ(self, cmd: int, payload: bytes, from_addr: int) -> bytes | None:
        if len(payload) == 1 and (cmd, payload[0]) in _FM_NAKED_CODES:
            self.guarded_reads.append((self.clock(), cmd, payload[0]))
            if self._mode == Mode.FM:
                self.refused_count += 1
                return self._civ_nak(from_addr, self._radio_addr)
        return super()._dispatch_civ(cmd, payload, from_addr)


@contextlib.asynccontextmanager
async def _production_stack(
    clock: VirtualClock,
) -> AsyncIterator[tuple[WebServer, _Ic705FmRadio]]:
    sim = ic705_lan_fake(cls=_Ic705FmRadio, clock=clock)
    assert isinstance(sim, _Ic705FmRadio)
    sim._mode = int(Mode.USB)
    await sim.start()
    radio = IcomRadio(
        host="127.0.0.1",
        port=sim.control_port,
        username="fm-transition",
        password="fm-transition",
        timeout=1.0,
        model="IC-705",
    )
    web: WebServer | None = None
    try:
        await _drive_to_completion(
            clock, radio.connect(), budget=_DRIVE_BUDGET_S, description="radio connect"
        )
        web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
        await _drive_to_completion(
            clock,
            web.start(),
            budget=_STARTUP_DEADLINE_S + _DRIVE_BUDGET_S,
            description="web server start with initial acquisition",
        )
        yield web, sim
    finally:
        try:
            if web is not None:
                await _drive_to_completion(
                    clock,
                    web.stop(),
                    budget=_DRIVE_BUDGET_S,
                    description="web server stop",
                )
        finally:
            # A spent drive budget fails loudly via ``pytest.fail``, whose
            # ``Failed`` inherits ``BaseException`` and passes through
            # ``suppress(Exception)`` — so the simulator shutdown lives in
            # its own ``finally``: no driver failure may skip ``sim.stop()``
            # and leak simulator sockets/tasks.
            try:
                with contextlib.suppress(Exception):
                    await _drive_to_completion(
                        clock,
                        radio.disconnect(),
                        budget=_DRIVE_BUDGET_S,
                        description="radio disconnect",
                    )
            finally:
                await sim.stop()


async def _public_state(web: WebServer) -> dict[str, Any]:
    status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/state")
    assert status == 200
    return json.loads(body)


async def _wait_for_state(
    clock: VirtualClock,
    web: WebServer,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    budget_s: float,
    what: str,
) -> dict[str, Any]:
    """Poll the delivered state until ``predicate`` holds, else fail loudly.

    Each lap advances virtual time (letting the production cadence, freshness
    and re-prime timers fire) and then re-reads the delivered state over a
    real socket. ``budget_s`` is a bound for a stuck run in virtual time,
    never the expected wait.
    """
    elapsed = 0.0
    state = await _public_state(web)
    while not predicate(state):
        if elapsed >= budget_s:
            seen = {
                leaf: (
                    state["main"][leaf],
                    state["fieldStatus"][f"main.{leaf}"]["availability"],
                )
                for leaf, _, _ in _FM_NAKED_READS
            }
            pytest.fail(
                f"{what} not met after {budget_s}s of virtual time; last state: "
                f"mode={state['main']['mode']!r} controls={seen}"
            )
        await clock.elapse(0.1)
        elapsed += 0.1
        state = await _public_state(web)
    return state


def _controls_available(state: dict[str, Any]) -> bool:
    status = state["fieldStatus"]
    return all(
        status[f"main.{leaf}"]["observed"] is True
        and status[f"main.{leaf}"]["availability"] == "available"
        and state["main"][leaf] is not None
        for leaf, _, _ in _FM_NAKED_READS
    )


def _controls_unavailable(state: dict[str, Any]) -> bool:
    status = state["fieldStatus"]
    return all(
        status[f"main.{leaf}"]["observed"] is False
        and status[f"main.{leaf}"]["availability"] == "unavailable"
        and state["main"][leaf] is None
        for leaf, _, _ in _FM_NAKED_READS
    )


async def _select_mode(
    clock: VirtualClock, web: WebServer, protocol: str, mode: str
) -> None:
    status, result = await _drive_to_completion(
        clock,
        _request(web, protocol, "set_mode", {"mode": mode}),
        budget=_DRIVE_BUDGET_S,
        description=f"set_mode {mode} over {protocol}",
    )
    assert status == (200 if protocol == "http" else None)
    assert result["ok"] is True


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("protocol", ["http", "ws"])
async def test_ic705_fm_transition_stops_the_reads_and_reacquires_in_usb(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, protocol: str
) -> None:
    """USB -> FM -> USB through the command endpoint, with no injected state.

    1. Start-up acquisition fills the four controls (the radio answers the
       reads from its recorded table) and the filter-shape read reaches the
       wire.
    2. FM is selected through the real endpoint. The production readback
       observes the mode, the freshness tick clears the controls, and for
       longer than the slowest contradicted cadence no read the radio
       refuses in FM reaches the wire.
    3. USB is selected again. Production cadence and priming reacquire the
       controls from the radio's replies, to the values read in step 1.
    """

    _scope_virtual_time(monkeypatch, virtual_clock)
    clock = virtual_clock
    async with _production_stack(clock) as (web, sim):
        state = await _wait_for_state(
            clock,
            web,
            lambda s: s["main"]["mode"] == "USB" and _controls_available(s),
            budget_s=_STARTUP_DEADLINE_S,
            what="start-up acquisition of the four controls in USB",
        )
        usb_values = {leaf: state["main"][leaf] for leaf, _, _ in _FM_NAKED_READS}
        assert any(
            (command, sub) == _FILTER_SHAPE_READ
            for _, command, sub in sim.guarded_reads
        ), "positive control: the filter-shape read must reach the wire in USB"
        assert sim.refused_count == 0

        await _select_mode(clock, web, protocol, "FM")
        await _wait_for_state(
            clock,
            web,
            lambda s: s["main"]["mode"] == "FM" and _controls_unavailable(s),
            budget_s=_TRANSITION_DEADLINE_S,
            what="FM observed and the four controls cleared",
        )
        fm_observed_at = clock()

        # Observe FM for longer than the slowest contradicted cadence; the
        # state must stay cleared throughout.
        elapsed = 0.0
        while elapsed < _FM_WINDOW_S:
            state = await _public_state(web)
            assert state["main"]["mode"] == "FM"
            assert _controls_unavailable(state)
            await clock.elapse(0.25)
            elapsed += 0.25
        stray = [
            (command, sub)
            for at, command, sub in sim.guarded_reads
            if at > fm_observed_at + _IN_FLIGHT_GRACE_S
            and (command, sub) in {(c, s) for _, c, s in _FM_NAKED_READS}
        ]
        assert stray == [], f"reads the radio refuses in FM reached the wire: {stray}"

        await _select_mode(clock, web, protocol, "USB")
        state = await _wait_for_state(
            clock,
            web,
            lambda s: s["main"]["mode"] == "USB" and _controls_available(s),
            budget_s=_TRANSITION_DEADLINE_S,
            what="USB observed and the four controls reacquired",
        )
        assert {leaf: state["main"][leaf] for leaf, _, _ in _FM_NAKED_READS} == (
            usb_values
        )
