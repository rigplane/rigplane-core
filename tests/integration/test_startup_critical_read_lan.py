"""MOR-5748: production LAN startup against command-specific reply loss/NAK."""

from __future__ import annotations

import asyncio
import importlib
import json
import time
from functools import partial
from types import SimpleNamespace

import pytest

from rigplane import cli, startup_abort
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.testing.timing import VirtualClock, await_until
from rigplane.web import web_startup
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom.faults import FaultPlan, FaultRule
from testkit.ic7610_fakes import ic7610_lan_fake

pytestmark = [pytest.mark.mock_integration, pytest.mark.timeout(45)]
FREQ = FieldPath.active("main", "freq_mode", "freq_hz")


class _FrequencyReplyLoss(FaultPlan):
    def decide(self, port, direction, packet, *, now=None):
        # DATA's CI-V payload starts at 0x15. Match the radio's data reply,
        # leaving echoes, other commands, control and keepalive untouched.
        civ = packet[0x15:]
        if (
            port == "civ"
            and direction == "to_client"
            and len(civ) == 12
            and civ[:2] == b"\xfe\xfe"
            and civ[3:6] == b"\x98\x25\x00"
        ):
            return super().decide(port, direction, packet, now=now)
        return [(0.0, packet)]


@pytest.mark.parametrize(
    ("outcome", "dropped_replies"),
    [
        pytest.param("refused", None, id="refused"),
        pytest.param("unanswered", None, id="unanswered"),
        pytest.param("unanswered", 1, id="one-reply-lost-recovers"),
        pytest.param("unanswered", 2, id="two-replies-lost-recovers"),
        pytest.param("unanswered", 3, id="three-replies-lost-fails-closed"),
    ],
)
@pytest.mark.usefixtures("isolated_eibi_cache")
async def test_main_frequency_startup_failure_and_second_start(
    outcome,
    dropped_replies,
    virtual_clock: VirtualClock,
    monkeypatch,
    capsys,
    tmp_path,
    record_property,
):
    clock = virtual_clock
    clock_source = SimpleNamespace(**(vars(time) | {"monotonic": clock}))
    for name in (
        "rigplane.runtime.radio",
        "rigplane.runtime._control_phase",
        "rigplane.runtime._civ_rx",
        "rigplane.runtime.managed_tx_authority",
        "rigplane.runtime.startup_steps",
        "rigplane.core.state_store",
        "rigplane.core.civ",
        "rigplane.core.acquisition_drain",
        "rigplane.core.acquisition_scheduler",
        "rigplane.web.web_startup",
        "rigplane.web.server",
        "rigplane_testkit.icom.simulator",
    ):
        module = importlib.import_module(name)
        monkeypatch.setattr(module, "time", clock_source)
    monkeypatch.setattr(
        web_startup, "RadioPoller", partial(web_startup.RadioPoller, clock=clock)
    )
    # Keep CLI lifecycle/configuration local to this row.
    import platformdirs

    from rigplane import _platformdirs_migration

    monkeypatch.setattr(platformdirs, "user_config_path", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        _platformdirs_migration, "migrate_legacy_platformdirs", lambda: None
    )
    monkeypatch.setattr(cli, "acquire_resident_lock", lambda identity: None)
    snapshots = []

    async def cmd_web(radio, args, *, managed_tx_composition=None, **kwargs):
        # Exercise the real web startup gate without audio or resident serving.
        server = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1",
                port=0,
                discovery=False,
                radio_model="IC-7610",
                await_initial_state=True,
                emit_startup_event=True,
            ),
        )
        if managed_tx_composition is not None:
            web_startup.prepare_managed_tx_observation_generation(server)
            await managed_tx_composition.bind_state_store(server.command_state_store)
            web_startup.attach_managed_tx_composition(server, managed_tx_composition)
        try:
            await server.start()
            return 0
        finally:
            scheduler = radio._acquisition_scheduler
            snapshots.append(
                (
                    scheduler.startup_defect,
                    web_startup._observed_paths(server, scheduler),
                    clock(),
                )
            )
            await server.stop()

    monkeypatch.setattr(cli, "_cmd_web", cmd_web)
    loss = _FrequencyReplyLoss(
        civ_to_client=FaultRule(drop_probability=1.0, max_packets=dropped_replies)
    )
    fake = ic7610_lan_fake(
        username="startup",
        password="startup",
        capture_civ_frames=True,
        fault_plan=None if outcome == "refused" else loss,
    )
    if outcome == "refused":
        fake.refused_civ_commands.add((0x25, 0x00))
    read_times = []
    dispatch = fake._dispatch_civ

    def record_read(cmd, payload, from_addr):
        if cmd == 0x25 and payload == b"\x00":
            read_times.append(clock())
        return dispatch(cmd, payload, from_addr)

    monkeypatch.setattr(fake, "_dispatch_civ", record_read)
    await fake.start()
    try:
        args = cli._build_parser().parse_args(
            [
                "--model",
                "IC-7610",
                "--backend",
                "lan",
                "--host",
                "127.0.0.1",
                "--control-port",
                str(fake.control_port),
                "--user",
                "startup",
                "--password",
                "startup",
                "web",
                "--managed",
                "--listen",
                "127.0.0.1",
                "--port",
                "0",
                "--no-rigctld",
            ]
        )
        for start in range(2):
            first_read = len(read_times)
            first_drop = loss.civ_to_client.dropped
            began = clock()
            task = asyncio.create_task(cli._run(args))

            async def advance():
                while not task.done():
                    await clock.elapse(0.01)
                    await asyncio.sleep(0)

            driver = asyncio.create_task(advance())
            try:
                await await_until(
                    lambda: task.done() or driver.done(),
                    timeout=60.0,
                    clock=clock,
                    description="bounded LAN startup and teardown",
                )
                if driver.done():
                    await driver
                code = await task
            finally:
                driver.cancel()
                await asyncio.gather(driver, return_exceptions=True)
                if not task.done():
                    task.cancel()
                    # Restore real timers for cleanup if the row failed.
                    clock.uninstall(asyncio.get_running_loop())
                await asyncio.gather(task, return_exceptions=True)
            output = capsys.readouterr()
            events = [
                json.loads(line)
                for line in output.out.splitlines()
                if line.startswith("{")
            ]
            exits = [
                event
                for line in output.out.splitlines()
                if (event := startup_abort.StartupExitEvent.from_json(line)) is not None
            ]
            assert len(exits) == sum(
                e.get("type") == "rigplane.startup.exit" for e in events
            ), output.out
            reads = read_times[first_read:]
            assert reads, f"the production client must send 25 00: {output.err}"
            record_property(f"{outcome}_{start}_exit_class", "exited_with_code")
            record_property(f"{outcome}_{start}_exit_code", code)
            record_property(f"{outcome}_{start}_total_seconds", clock() - began)
            record_property(
                f"{outcome}_{start}_read_budget_seconds", snapshots[-1][2] - reads[0]
            )
            record_property(f"{outcome}_{start}_reads", len(reads))
            record_property(
                f"{outcome}_{start}_dropped_replies",
                loss.civ_to_client.dropped - first_drop,
            )
            initial_state_end = [
                e
                for e in events
                if e.get("type") == "rigplane.startup.step"
                and e.get("step") == "initial-state"
                and e.get("phase") == "end"
            ]
            assert len(initial_state_end) == 1, output.err
            gate_seconds = initial_state_end[0]["elapsed_ms"] / 1000
            record_property(f"{outcome}_{start}_gate_seconds", gate_seconds)
            if dropped_replies is not None:
                assert loss.civ_to_client.dropped == dropped_replies, output.err
            if len(reads) >= 3:
                record_property(
                    f"{outcome}_{start}_three_reads_seconds", reads[2] - reads[0]
                )
            recovers = dropped_replies is not None and (dropped_replies < 3 or start == 1)
            if recovers:
                assert code == 0, output.err
                assert exits == []
                assert initial_state_end[0]["outcome"] == "ok"
                assert snapshots[-1][0] is None
                assert FREQ in snapshots[-1][1]
                assert len(reads) >= (dropped_replies + 1 if start == 0 else 1)
                continue
            assert code == 1, output.err
            assert len(exits) == 1, output
            assert initial_state_end[0]["outcome"] == "error"
            event = exits[0]
            record_property(f"{outcome}_{start}_exit_event", event.to_json())
            assert event.exit_class == "exited_with_code"
            assert event.exit_code == code
            failure = event.critical_read
            assert failure.path == str(FREQ)
            assert failure.command == "25 00"
            assert failure.outcome == outcome
            assert failure.attempts == 3
            assert 0 < failure.elapsed_seconds < 60
            assert snapshots[-1][0] is not None
            assert failure == snapshots[-1][0].critical_read
            assert len(reads) >= 3
            assert failure.elapsed_seconds == pytest.approx(gate_seconds, abs=0.1)
            assert failure.elapsed_seconds <= snapshots[-1][2] - reads[0]
            assert str(FREQ) in output.err
            assert "command '25 00'" in output.err
            assert "after 3 failed reads" in output.err
            assert outcome in output.err
            assert "Refusing to start a half-working server." in output.err
    finally:
        await fake.stop()
    assert not any(frame[4:7] == b"\x1c\x00\x01" for frame in fake.civ_frames_received)
