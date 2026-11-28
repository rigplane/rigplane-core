"""Tests for safe read-only Hamlib probing and candidate ranking."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer, FakeRigctldState
from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata
from rigplane.backends.rigctld_client import RigctldTransport
from rigplane.discovery import (
    HamlibProbeTarget,
    ProbeOptions,
    probe_hamlib_rigctld_targets,
    rank_hamlib_probe,
)
from rigplane.testing.timing import VirtualClock, await_until

pytestmark = pytest.mark.timeout(60)

_ALLOWED_PROBE_COMMANDS = {r"\get_info", "f", "m"}
_FORBIDDEN_PROBE_COMMANDS = {
    "t",
    "T",
    "F",
    "M",
    "V",
    "L",
    "U",
    "S",
    "w",
    r"\dump_state",
}


def _catalog(*models: HamlibModelMetadata) -> HamlibModelCatalog:
    return HamlibModelCatalog(models={model.model_id: model for model in models})


def test_disabled_probe_options_do_no_io() -> None:
    def transport_factory(**_kwargs: object) -> object:
        raise AssertionError("disabled probe must not create a transport")

    result = asyncio.run(
        probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host="127.0.0.1", port=4532)],
            options=ProbeOptions(enabled=False),
            _transport_factory=transport_factory,
        )
    )

    assert result == []


async def test_successful_probe_ranks_exact_identity_high_and_uses_read_only_commands() -> (
    None
):
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7610", status="Stable")
    )
    state = FakeRigctldState(info="Model 3073 Icom IC-7610")

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port, model_id=3073)],
            options=ProbeOptions(enabled=True, command_timeout=0.1),
            catalog=catalog,
        )

    assert len(results) == 1
    candidate = results[0].candidates[0]
    assert candidate.confidence == "high"
    assert candidate.suggested_backend == "hamlib"
    assert candidate.suggested_model == "3073 Icom IC-7610"
    assert candidate.safe_next_action == "read_only_probe_confirmed"
    assert {record.operation for record in results[0].audit} == {
        "read_info",
        "read_frequency",
        "read_mode",
    }
    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS
    assert not (set(server.commands_seen) & _FORBIDDEN_PROBE_COMMANDS)


def test_ranking_returns_multiple_confirmation_candidates_when_ambiguous() -> None:
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7610"),
        HamlibModelMetadata(model_id=3074, name="Icom IC-7600"),
    )

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="private-radio.lan", port=4532),
        catalog=catalog,
        info_text="Icom",
        frequency_readable=True,
        mode_readable=True,
    )

    assert [candidate.suggested_model for candidate in candidates] == [
        "3073 Icom IC-7610",
        "3074 Icom IC-7600",
    ]
    assert {candidate.confidence for candidate in candidates} == {"medium"}
    assert {candidate.safe_next_action for candidate in candidates} == {"confirm_model"}


def test_ranking_degrades_to_low_when_catalog_is_unavailable() -> None:
    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="127.0.0.1", port=4532, model_id=9999),
        catalog=HamlibModelCatalog(
            models={},
            degraded_reason="hamlib model list unavailable: tool not found",
        ),
        info_text="Model 9999 Example Rig",
        frequency_readable=True,
        mode_readable=True,
    )

    assert len(candidates) == 1
    assert candidates[0].confidence == "low"
    assert candidates[0].safe_next_action == "manual_configuration_required"


async def test_probe_handles_unsupported_get_info_and_malformed_reads() -> None:
    behavior = FakeRigctldBehavior(
        unsupported_commands={r"\get_info"},
        malformed_responses={"f": b"PRIVATE_FREQUENCY=14074000\n", "m": b"USB\nbad\n"},
    )

    async with FakeRigctldServer(behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.1),
            catalog=_catalog(),
        )

    assert len(results) == 1
    assert results[0].candidates[0].confidence == "low"
    assert {record.status for record in results[0].audit} == {
        "unsupported",
        "malformed",
    }
    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS


async def test_probe_timeout_audit_is_redacted() -> None:
    behavior = FakeRigctldBehavior(command_delays={"f": 0.2})

    async with FakeRigctldServer(behavior=behavior) as server:
        port = server.port
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.01),
            catalog=_catalog(),
        )

    audit_text = repr(results[0].audit)
    assert "timeout" in audit_text
    assert server.host not in audit_text
    assert str(port) not in audit_text
    assert "14074000" not in audit_text
    assert r"\get_info" not in audit_text
    assert "PRIVATE" not in audit_text


async def _drive_until(
    condition: Callable[[], object],
    description: str,
    clock: VirtualClock,
    deadline: float,
    *,
    step: float = 0.005,
) -> None:
    """Step virtual time forward until a real socket delivery lands.

    `await_until` alone cannot release a condition parked behind a virtual
    timer (it never advances the clock); one upfront `elapse` cannot cover
    socket progress that arrives later (a later stale-drain poll would be
    scheduled past the frozen clock and hang). Stepping stops at the first
    delivery, so a configured response delay past that point and the probe's
    own command/target timeouts never fire. `deadline` is an absolute virtual
    time inside the probe's target bound; passing it is a plain bound for a
    stuck run, not a retry of the operation.
    """
    while not condition():
        if clock() >= deadline:
            raise AssertionError(
                f"stalled waiting for {description} "
                f"(virtual deadline {deadline}); "
                "something awaits an event only clock.elapse() could release"
            )
        await clock.elapse(step)


async def test_probe_cancellation_closes_transport(
    virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    behavior = FakeRigctldBehavior(command_delays={"f": 1.0})

    # Each probe read parks once in the transport's 1 ms stale-drain poll (a
    # virtual timer). Count entries so a poll is only ever advanced after the
    # probe has entered it: advancing earlier would schedule a later poll past
    # the frozen clock, and a bare delivery wait would never release it.
    drain_entries: list[str] = []
    original_drain_stale = RigctldTransport._drain_stale

    async def _counting_drain_stale(
        self: RigctldTransport,
        command: str,
        reader: asyncio.StreamReader | None,
        writer: asyncio.StreamWriter | None,
    ) -> None:
        drain_entries.append(command)
        await original_drain_stale(self, command, reader, writer)

    monkeypatch.setattr(RigctldTransport, "_drain_stale", _counting_drain_stale)

    async with FakeRigctldServer(behavior=behavior) as server:
        task = asyncio.ensure_future(
            probe_hamlib_rigctld_targets(
                [HamlibProbeTarget(host=server.host, port=server.port)],
                options=ProbeOptions(enabled=True, command_timeout=2.0),
                catalog=_catalog(),
            )
        )
        # Shared virtual budget for all four stages: it stays under the 1 s
        # target bound, while the 2 s command bound, the 1 s scripted server
        # delay and the 60 s real watchdog never fire on this path.
        stop_by = virtual_clock() + 0.9
        try:
            # Info read: drive until its drain is entered (past the real
            # connect), expire that 1 ms poll, then wait for the real
            # delivery (the server logging the command).
            await _drive_until(
                lambda: len(drain_entries) >= 1,
                "the probe to enter its info stale-drain",
                virtual_clock,
                stop_by,
            )
            await _drive_until(
                lambda: r"\get_info" in server.commands_seen,
                "the probe to send its info read",
                virtual_clock,
                stop_by,
            )
            # Frequency read: same staging, then the probe parks in the
            # server's 1 s scripted delay (virtual, never fired) mid-read.
            await _drive_until(
                lambda: len(drain_entries) >= 2,
                "the probe to enter its frequency stale-drain",
                virtual_clock,
                stop_by,
            )
            await _drive_until(
                lambda: "f" in server.commands_seen,
                "the probe to send its frequency read",
                virtual_clock,
                stop_by,
            )
            assert drain_entries == [r"\get_info", "f"]
            assert not task.done()
            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS


async def test_probe_bounds_concurrency_and_serializes_same_target(
    virtual_clock: VirtualClock,
) -> None:
    active_total = 0
    max_total = 0
    active_by_target: dict[tuple[str, int], int] = {}
    max_by_target: dict[tuple[str, int], int] = {}
    commands: list[str] = []

    class TrackingTransport:
        def __init__(self, *, host: str, port: int, timeout: float) -> None:
            self.host = host
            self.port = port
            self.timeout = timeout
            self.closed = False
            self.connected = False

        async def connect(self) -> None:
            nonlocal active_total, max_total
            key = (self.host, self.port)
            active_total += 1
            active_by_target[key] = active_by_target.get(key, 0) + 1
            max_total = max(max_total, active_total)
            max_by_target[key] = max(
                max_by_target.get(key, 0),
                active_by_target[key],
            )
            self.connected = True

        async def query(self, command: str, *, response_lines: int) -> list[str]:
            commands.append(command)
            await asyncio.sleep(0.01)
            if command == r"\get_info":
                return ["Model 3073 Icom IC-7610"]
            if command == "f":
                return ["14074000"]
            if command == "m":
                return ["USB", "2400"]
            raise AssertionError(f"unexpected command {command}")

        async def close(self) -> None:
            nonlocal active_total
            if self.closed or not self.connected:
                return
            key = (self.host, self.port)
            self.closed = True
            self.connected = False
            active_total -= 1
            active_by_target[key] -= 1

    catalog = _catalog(HamlibModelMetadata(model_id=3073, name="Icom IC-7610"))

    # The fake transport's 10 ms per-query pause is a virtual timer: run the
    # probe as a task and advance the clock past every pause (three reads per
    # target, well inside the 1 s target bound), then collect the result once
    # the real completion lands.
    probe_task = asyncio.ensure_future(
        probe_hamlib_rigctld_targets(
            [
                HamlibProbeTarget(host="target-a.example", port=4532, model_id=3073),
                HamlibProbeTarget(host="target-a.example", port=4532, model_id=3073),
                HamlibProbeTarget(host="target-b.example", port=4532, model_id=3073),
            ],
            options=ProbeOptions(enabled=True, max_concurrency=2, command_timeout=0.2),
            catalog=catalog,
            _transport_factory=TrackingTransport,
        )
    )
    await virtual_clock.elapse(0.5)
    await await_until(
        probe_task.done,
        timeout=10.0,
        description="the bounded probe to finish",
    )
    results = probe_task.result()

    assert len(results) == 3
    assert max_total <= 2
    assert max_by_target[("target-a.example", 4532)] == 1
    assert set(commands) <= _ALLOWED_PROBE_COMMANDS
