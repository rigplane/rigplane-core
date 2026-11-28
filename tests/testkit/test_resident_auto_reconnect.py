"""A resident CLI command reconnects a LAN radio after a power-cycle.

The production ``IcomRadio`` is built by the CLI's own dispatch
(``rigplane.cli._run`` for ``serve``: ``_build_backend_config`` then
``create_radio``), so the reconnect settings it carries are the ones the
command passes. The command body is replaced by a coroutine that reboots the
single-owner ``MockIcomRadio`` and waits for the client to come back.

Time runs on the shared virtual clock: the suite's ``virtual_clock``
fixture makes the test loop's own timers virtual, the LAN modules that read
the monotonic clock directly are scoped to it (see
``_virtual_backend_time``), and the serve task is driven with
``clock.elapse`` while the simulator and the radio talk over real loopback
sockets. No wall-clock sleep bounds the scenario.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Iterator
from typing import Any

import pytest

from rigplane import cli
from rigplane.core import transport
from rigplane.runtime import _civ_rx, _control_phase, radio_reconnect, session_lifecycle
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.testing.timing import VirtualClock

from rigplane_testkit.icom import MockIcomRadio
from rigplane_testkit.icom import simulator as sim_engine

from _perf_helpers import fast_connect

# Outlasts the lifecycle recovery (three soft attempts, each a CI-V discovery
# of DISCOVERY_RETRIES tries of DISCOVERY_TIMEOUT), so the radio is still dark
# when it exhausts. Virtual seconds on the shared clock, like every duration
# below.
_DOWN_FOR_S = 45.0
_RECOVERY_BUDGET_S = 15.0
_SETTLE_S = 3.0
# Stuck-run guard for the whole serve task (initial connect, the outage, the
# recovery, the settle window and the session teardown): a frozen clock with
# nothing advancing it fails here instead of hanging on ``elapse``.
_RUN_BUDGET_S = 120.0
_GRANULE_S = 0.25
_MARKERS = (
    "handing off to lifecycle recovery",
    "Soft reconnect exhausted",
    "Watchdog: no activity",
    "Reconnect attempt",
    "Reconnected successfully",
)


@contextlib.contextmanager
def _virtual_backend_time(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> Iterator[None]:
    """Run the LAN serve path on ``clock`` instead of the wall clock.

    The test's own loop already runs on ``clock`` (the ``virtual_clock``
    fixture), which covers ``asyncio.sleep``/``wait_for``/``call_later`` in
    the radio, the transports and the simulator's reboot scheduling. The
    modules below also read the monotonic clock directly — the watchdog idle
    math, the recovery cooldown/deadline bookkeeping, the CI-V data-watchdog
    and renewal stamps, and the simulator's dark/busy windows — so the clock
    is scoped into them; their real ``asyncio`` API is kept so their sleeps
    stay timers that ``clock.elapse()`` fires in order instead of jumps that
    skip the queue.
    """
    with monkeypatch.context() as scoped:
        for module in (
            sim_engine,
            radio_reconnect,
            session_lifecycle,
            _civ_rx,
            _control_phase,
            transport,
        ):
            clock.scope_to(scoped, module)
            scoped.setattr(module, "asyncio", asyncio)
        yield


async def _drive(run: asyncio.Task[int], clock: VirtualClock) -> int:
    """Elapse ``clock`` until the serve task finishes or the budget runs out.

    The scenario runs as a task while the clock advances in ``_GRANULE_S``
    steps (each :meth:`VirtualClock.elapse` fires every timer on the way and
    settles loop callbacks, so real loopback I/O interleaves with timer
    progress). Awaiting the run directly would freeze on a virtual timer
    nothing else moves. On success the run's own result (or exception) is
    returned (or raised); only an exhausted budget raises
    ``AssertionError``. Budget exhaustion — or an :meth:`VirtualClock.elapse`
    failure — cancels the run task and awaits it (suppressing
    ``CancelledError``) before raising, so no radio operation keeps running
    into teardown.
    """
    spent = 0.0
    try:
        while not run.done():
            if spent >= _RUN_BUDGET_S:
                break
            await clock.elapse(min(_GRANULE_S, _RUN_BUDGET_S - spent))
            spent += _GRANULE_S
        if run.done():
            return run.result()
    except BaseException:  # noqa: BLE001 — must free the orphaned run task
        if not run.done():
            run.cancel()
            try:
                await run
            except asyncio.CancelledError:
                pass
        raise
    run.cancel()
    try:
        await run
    except asyncio.CancelledError:
        pass
    raise AssertionError(
        f"serve task did not finish within {_RUN_BUDGET_S:g} virtual s"
    )


@pytest.fixture
async def sim() -> AsyncGenerator[MockIcomRadio]:
    server = MockIcomRadio(single_owner=True, keepalive_hold_s=2.0)
    await server.start()
    yield server
    await server.stop()


class _Trail(logging.Handler):
    """Every INFO-and-above ``rigplane`` record, with virtual seconds since creation."""

    def __init__(self, clock: VirtualClock) -> None:
        super().__init__(level=logging.INFO)
        self._clock = clock
        self._t0 = clock()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            text = f"{text} | {record.exc_info[1]}"
        offset = self._clock() - self._t0
        self.lines.append(f"{offset:7.2f}s {record.name} {text}")

    def marker_order(self) -> list[str]:
        """The markers in log order, a repeated marker counted once in a row."""
        order: list[str] = []
        for line in self.lines:
            for marker in _MARKERS:
                if marker in line and (not order or order[-1] != marker):
                    order.append(marker)
        return order


@pytest.mark.timeout(120)
async def test_serve_reconnects_a_lan_radio_after_a_power_cycle(
    virtual_clock: VirtualClock,
    sim: MockIcomRadio,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ICOM_PASS", "testpass")
    monkeypatch.setattr(cli, "check_ports_available", lambda _bindings: None)
    args = cli._build_parser().parse_args(
        [
            "--host",
            "127.0.0.1",
            "--control-port",
            str(sim.control_port),
            "--user",
            "testuser",
            "--model",
            "IC-7610",
            "serve",
            "--listen",
            "127.0.0.1",
        ]
    )
    facts: dict[str, Any] = {}
    statuses: list[dict[str, Any]] = []

    async def power_cycle(radio: Any, _args: Any) -> int:
        radio.set_reconnect_status_callback(statuses.append)
        facts["old_token"] = radio._token
        claims_before = sim.session_claims
        logins_before = sim.login_count
        busy_before = sim.busy_rejects
        sim.reboot(at=0.1, down_for=_DOWN_FOR_S, busy_for=0.0)
        # The outer driver (``_drive``) advances the virtual clock; this
        # loop only yields to the loop so timers fire and loopback I/O
        # settles. The virtual budget mirrors the old wall-clock deadline:
        # past it the run records the miss and the assertions below fail.
        started = virtual_clock()
        while virtual_clock() - started < _DOWN_FOR_S + _RECOVERY_BUDGET_S:
            if statuses and statuses[-1]["state"] == "connected" and radio.connected:
                break
            await asyncio.sleep(0)
        facts["conn_state"] = radio.conn_state
        facts["connected"] = radio.connected
        facts["logins"] = sim.login_count - logins_before
        facts["claims"] = sim.session_claims - claims_before
        facts["busy"] = sim.busy_rejects - busy_before
        facts["owner"] = sim.owner
        # The settle window used to be a wall-clock sleep; elapsing the same
        # virtual seconds fires every timer a spurious second login could
        # ride on, so the counters below still prove none happened.
        settle_until = virtual_clock() + _SETTLE_S
        while virtual_clock() < settle_until:
            await asyncio.sleep(0)
        facts["settled_logins"] = sim.login_count - logins_before
        facts["settled_busy"] = sim.busy_rejects - busy_before
        facts["token"] = radio._token
        facts["sim_token"] = sim.token
        facts["freq"] = await radio.get_freq() if radio.connected else None
        return 0

    monkeypatch.setattr(cli, "_cmd_serve", power_cycle)
    trail = _Trail(virtual_clock)
    rigplane_logger = logging.getLogger("rigplane")
    previous_level = rigplane_logger.level
    rigplane_logger.setLevel(logging.INFO)
    rigplane_logger.addHandler(trail)
    try:
        with _virtual_backend_time(monkeypatch, virtual_clock):
            with fast_connect():
                rc = await _drive(asyncio.create_task(cli._run(args)), virtual_clock)
    finally:
        rigplane_logger.removeHandler(trail)
        rigplane_logger.setLevel(previous_level)

    timeline = "\n".join(trail.lines)
    counts = (
        f"logins={facts['logins']}/{facts['settled_logins']} "
        f"busy_rejects={facts['busy']}/{facts['settled_busy']} "
        f"claims={facts['claims']}"
    )
    assert rc == 0, capsys.readouterr().err
    # No double reconnect: at most one login was accepted, and the simulator
    # refused none as a second session.
    assert facts["logins"] <= 1 and facts["settled_logins"] <= 1, (
        f"{counts}\n{timeline}"
    )
    assert facts["busy"] == 0 and facts["settled_busy"] == 0, f"{counts}\n{timeline}"
    assert facts["connected"] is True, f"{counts}\n{timeline}"
    assert facts["conn_state"] is RadioConnectionState.CONNECTED
    states = [s["state"] for s in statuses]
    assert states[-1] == "connected" and states.count("connected") == 1, statuses
    assert "reconnecting" in states[:-1], statuses
    assert facts["settled_logins"] == 1, counts
    # The held session is a fresh post-reboot claim, not a refresh of the
    # pre-reboot one: a reconnecting client may legitimately reuse its UDP
    # source port and my_id, so owner identity cannot prove freshness —
    # the simulator's claim counter does (MOR-4214).
    assert facts["claims"] == 1, counts
    assert facts["token"] == facts["sim_token"] != facts["old_token"]
    assert facts["freq"] == 14_074_000
    assert trail.marker_order() == [
        "handing off to lifecycle recovery",
        "Soft reconnect exhausted",
        "Reconnect attempt",
        "Reconnected successfully",
    ], timeline
    assert facts["owner"] is not None, counts
