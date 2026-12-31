"""MOR-5748: production LAN startup against command-specific reply loss/NAK."""

from __future__ import annotations

import asyncio
import faulthandler
import json
import os
import sys
import time

import pytest

from rigplane import cli, startup_abort
from rigplane.core.acquisition_scheduler import AcquisitionScheduler
from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.testing.timing import await_until
from rigplane.web import web_startup
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.icom.faults import FaultPlan, FaultRule
from testkit.ic7610_fakes import ic7610_lan_fake

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.timeout(120),
    pytest.mark.realtime(
        reason="production LAN startup uses real UDP sockets and answer-window timers"
    ),
]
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
        pytest.param("unanswered", 3, id="three-replies-lost-recovers"),
        pytest.param(
            "silence-then-refused",
            3,
            id="three-replies-lost-then-nak",
            # Quarantined in the merge queue only: its event loop once stood
            # still for 38 s with no cause found. It still runs on PRs and main,
            # where the stack dump below names the blocker (MOR-7042).
            marks=pytest.mark.skipif(
                os.environ.get("GITHUB_EVENT_NAME") == "merge_group",
                reason="MOR-7042: quarantined in the merge queue",
            ),
        ),
    ],
)
@pytest.mark.usefixtures("isolated_eibi_cache")
async def test_main_frequency_startup_failure_and_second_start(
    outcome,
    dropped_replies,
    monkeypatch,
    capsys,
    tmp_path,
    record_property,
):
    # Keep CLI lifecycle/configuration local to this row.
    import platformdirs

    from rigplane import _platformdirs_migration

    monkeypatch.setattr(platformdirs, "user_config_path", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        _platformdirs_migration, "migrate_legacy_platformdirs", lambda: None
    )
    monkeypatch.setattr(cli, "acquire_resident_lock", lambda identity: None)
    snapshots = []
    retry_starts = []
    gate_opened = []
    startup_gap = web_startup._startup_gap_seconds

    def record_gate_open(radio):
        # The gate asks for this after its startup log, right before it takes
        # its own start time, so a slow log write stays outside the window.
        gap = startup_gap(radio)
        gate_opened.append(time.monotonic())
        return gap

    monkeypatch.setattr(web_startup, "_startup_gap_seconds", record_gate_open)
    gate_closed = []
    record_defect = web_startup._record_critical_startup_defect

    def record_gate_close(*args, **kwargs):
        gate_closed.append(time.monotonic())
        return record_defect(*args, **kwargs)

    monkeypatch.setattr(
        web_startup, "_record_critical_startup_defect", record_gate_close
    )
    retry_exhausted = AcquisitionScheduler.startup_read_retry_exhausted

    def record_retry(self, path, *, attempts, initial_budget, now):
        if (
            path == FREQ
            and attempts >= initial_budget
            and not self.startup_read_retry_pending(path)
        ):
            retry_starts.append(now)
        return retry_exhausted(
            self, path, attempts=attempts, initial_budget=initial_budget, now=now
        )

    monkeypatch.setattr(
        AcquisitionScheduler, "startup_read_retry_exhausted", record_retry
    )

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
                    time.monotonic(),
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
            read_times.append(time.monotonic())
            if outcome == "silence-then-refused" and len(read_times) > 3:
                fake.refused_civ_commands.add((0x25, 0x00))
        return dispatch(cmd, payload, from_addr)

    monkeypatch.setattr(fake, "_dispatch_civ", record_read)
    monkeypatch.setenv("ICOM_PASS", "startup")
    timing_reports = []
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
            first_retry = len(retry_starts)
            first_drop = loss.civ_to_client.dropped
            began = time.monotonic()
            task = asyncio.create_task(cli._run(args))
            # A stalled loop is otherwise anonymous: print every thread's stack
            # while it is still stuck (MOR-7042). A healthy start takes about 11 s.
            faulthandler.dump_traceback_later(20.0, file=sys.__stderr__)
            try:
                await await_until(
                    task.done,
                    timeout=40.0,
                    description="bounded LAN startup and teardown",
                )
                code = await task
            finally:
                faulthandler.cancel_dump_traceback_later()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                total_seconds = time.monotonic() - began
                record_property(f"{outcome}_{start}_total_seconds", total_seconds)
                timing_reports.append(
                    f"start={start} outcome={outcome} dropped_replies={dropped_replies} "
                    f"total_seconds={total_seconds:.3f}"
                )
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
            for event in exits:
                elapsed_seconds = event.critical_read.elapsed_seconds
                record_property(f"{outcome}_{start}_elapsed_seconds", elapsed_seconds)
                timing_reports.append(
                    f"start={start} elapsed_seconds={elapsed_seconds}"
                )
            assert len(exits) == sum(
                e.get("type") == "rigplane.startup.exit" for e in events
            ), output.out
            reads = read_times[first_read:]
            assert reads, f"the production client must send 25 00: {output.err}"
            record_property(f"{outcome}_{start}_exit_class", "exited_with_code")
            record_property(f"{outcome}_{start}_exit_code", code)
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
            timing_reports.append(
                f"start={start} exit_code={code} gate_seconds={gate_seconds:.3f} "
                f"reads={len(reads)} dropped_replies={loss.civ_to_client.dropped - first_drop}"
            )
            if len(retry_starts) > first_retry:
                extra_seconds = snapshots[-1][2] - retry_starts[first_retry]
                record_property(f"{outcome}_{start}_extra_seconds", extra_seconds)
                timing_reports.append(
                    f"start={start} extra_seconds={extra_seconds:.3f}"
                )
                assert 0 < extra_seconds <= 10.1
            if dropped_replies is not None:
                assert loss.civ_to_client.dropped == dropped_replies, output.err
            if len(reads) >= 3:
                record_property(
                    f"{outcome}_{start}_three_reads_seconds", reads[2] - reads[0]
                )
            if dropped_replies == 3 and start == 0:
                assert len(retry_starts) == first_retry + 1, output.err
            recovers = dropped_replies is not None and outcome != "silence-then-refused"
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
            # The failure's time is the gate's own, from its opening to the
            # record of the defect. The startup step also does work around the
            # gate, which a busy host stretches without bound (MOR-6455).
            assert len(gate_opened) == start + 1
            gate_loop_seconds = gate_closed[-1] - gate_opened[start]
            assert failure.path == str(FREQ)
            assert failure.command == "25 00"
            assert failure.outcome == (
                "refused" if outcome == "silence-then-refused" else outcome
            )
            if outcome == "silence-then-refused":
                if start == 0:
                    assert 4 <= failure.attempts <= 5
                else:
                    assert failure.attempts == 3
                assert len(reads) <= 6
                assert len(retry_starts) == first_retry + (start == 0)
                assert failure == snapshots[-1][0].critical_read
                assert 0 < failure.elapsed_seconds < 40
                assert failure.elapsed_seconds <= gate_loop_seconds <= gate_seconds
                assert failure.elapsed_seconds == pytest.approx(
                    gate_loop_seconds, abs=0.1
                )
                assert "refused" in output.err
                assert "Refusing to start a half-working server." in output.err
                assert FREQ not in snapshots[-1][1]
                continue
            expected_attempts = 3 if outcome == "refused" else 5
            assert failure.attempts == expected_attempts
            assert 0 < failure.elapsed_seconds < 40
            assert snapshots[-1][0] is not None
            assert failure == snapshots[-1][0].critical_read
            # A fire-and-forget initial fetch is not a correlated refusal
            # attempt. Unanswered accounting includes that fetch (MOR-4995).
            assert len(reads) == failure.attempts + (outcome == "refused")
            assert failure.elapsed_seconds <= gate_loop_seconds <= gate_seconds
            assert failure.elapsed_seconds == pytest.approx(gate_loop_seconds, abs=0.1)
            assert failure.elapsed_seconds <= snapshots[-1][2] - reads[0]
            assert str(FREQ) in output.err
            assert "command '25 00'" in output.err
            if outcome == "refused":
                assert "after 3 failed reads" in output.err
                assert len(retry_starts) == first_retry
            else:
                assert "after 5 read attempts" in output.err
                assert "the radio did not answer" in output.err
                assert len(retry_starts) == first_retry + 1
            assert outcome in output.err
            assert "Refusing to start a half-working server." in output.err
        assert not any(
            frame[4:7] == b"\x1c\x00\x01" for frame in fake.civ_frames_received
        )
    except AssertionError as exc:
        raise AssertionError(f"{exc}\n" + "\n".join(timing_reports)) from exc
    finally:
        try:
            await fake.stop()
        finally:
            with capsys.disabled():
                print("\n".join(timing_reports))
