"""20-second smoke of the operated soak driver against the simulator.

Drives the full in-process production stack — ``MockIcomRadio`` +
``IcomRadio`` + ``WebServer`` + ``RigctldServer`` — through the soak driver
(``scripts/soak/soak_driver.py``) at 1-second cadences with one forced
radio disconnect/connect, and pins:

* the JSON report shape and an INCOMPLETE verdict for the short run (the
  RSS criterion correctly reports NOT_EVALUATED below its fit-span floor, so
  the run cannot certify);
* the verdict rule (``_verdict``): FAIL on an error or any FAIL, PASS only
  when every criterion passed, INCOMPLETE otherwise, and an exit status of 0
  for PASS alone;
* the pass-criterion math itself, on synthetic one-hour samples
  (``evaluate_report``): a small slope passes, a steep one fails, and a
  reconnect-window allocation burst is excluded from the fit;
* the sampler's per-field merge: runtime ``process`` fields (PR #4044
  names) first, driver-side measurement for each field the runtime did
  not report, and the live connection status from the state document;
* the recovery criterion's teeth without an injected blackout
  (``fault_drop=0.0``): suppressing only the connect POST with a
  budget below the stack's self-recovery time must report an
  unrecovered disconnect and a FAIL verdict, and a disconnect that
  never happened must not count as recovered;
* a ``ps`` failure (OSError or its 10 s timeout) in the driver-side
  RSS fallback leaves the field None instead of raising into the
  reconnect cycle's stability probe;
* the report file and its ``verdict`` field survive a stack-teardown
  ``stop()`` that raises;
* the simulator holds the session through a late control ping like the
  real IC-7610 (MOR-5229): with the constructor's accelerated 0.5 s hold
  (one ping period) a ping held for one period let the hold expire and
  the radio drop a live client — the retired token behind the watchdog
  reconnect that CI's post probe sampled;
* a reconnect cycle still running at the run deadline must not wedge
  the run (the periodic loops must always yield);
* the multi-session TX scenario (MOR-3538): every end mode of the holder
  (unkey, delete, cut, silent) passes beside the other criteria, and the
  criterion fails when a silent holder keeps the transmitter or a session
  outlives its channel — for unkey, cut and half_open alike, and with the
  leases forced old at the close.
* the deadline completion (MOR-5260): a first TX execution delayed past
  the window still runs as real events in shutdown and fails on a
  sabotaged leak; a partial first round drains exactly its remainder and
  a certified run starts no extra cycles; a stalled controller reply hits
  the 60 s shutdown bound and records a FAIL; cancelling mid-completion
  still finishes every driver-owned task.
* the post-reconnect stability settle (MOR-3575): a transient surplus
  that drains after recovery passes once settled — even across a long
  flat plateau mid-drain, for FDs and task counts alike, and whether or
  not probe/task capture is on — a persistent one still fails after the
  full window, and the settle gives up at its window or on a hung
  sample. The feeds are scripted; the window test drives a controlled
  monotonic clock so the deadline itself ends the settle, and the
  hung-sample test parks the late sample on an event against a virtual
  50 ms window the test advances past, so the in-task timeout on the
  remaining window ends it deterministically. The step sleep is clamped
  to the remaining window, a sample cancelled inside the ``ps`` fallback
  kills and reaps its child before the cancellation propagates, and the
  settle's own bound adds no task to the counts it takes: on the shared
  virtual clock a task delta exactly at tolerance must still settle,
  measured by both count routes with the CI interpreter's task-wrapping
  ``wait_for`` semantics emulated (Python 3.11; 3.12+ await in-task);
 * the probe's own instruments cannot mask a real leak (MOR-3575 round
   2), over a live HTTP probe path with per-route assertions.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import Mock

import pytest
import aiohttp
from rigplane_testkit.icom.faults import FaultPlan, FaultRule
from serial_stub import SerialMockRadio

from rigplane.audio.session import AudioSessionState
from rigplane.core.transport import PING_PERIOD
from rigplane.runtime.controller_authority import ControllerAuthority
from rigplane.runtime.radio import IcomRadio
from rigplane.testing.timing import VirtualClock, await_until, virtual_clock
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.server import WebServer
from scripts.soak import soak_driver

# asyncio_mode=auto (pyproject.toml) drives the async tests; no marker.

RSS_LIMIT = 50 * 1024 * 1024


def _smoke_config(**overrides: Any) -> soak_driver.SoakConfig:
    defaults: dict[str, Any] = dict(
        duration_s=20.0,
        report_path="",
        tune_interval_s=1.0,
        mode_interval_s=2.0,
        rigctld_interval_s=2.0,
        reconnect_interval_s=8.0,
        metrics_interval_s=1.0,
        reconnect_budget_s=25.0,
        fault_drop=0.0,
        fault_duration_s=3.0,
        rss_warmup_s=5.0,
        # The multi-session TX scenario has its own tests below; the others
        # keep the stack they were written against.
        tx_sessions_interval_s=0.0,
    )
    defaults.update(overrides)
    return soak_driver.SoakConfig(**defaults)


def _hour_of_samples(
    slope_bytes_per_s: float, step_s: float = 30.0
) -> list[soak_driver.ProcessSample]:
    base = 80 * 1024 * 1024
    return [
        soak_driver.ProcessSample(
            t_s=t,
            rss_bytes=int(base + slope_bytes_per_s * t),
            fds=20,
            asyncio_tasks=25,
            connection="connected",
        )
        for t in [i * step_s for i in range(int(3600 / step_s) + 1)]
    ]


def _one_reconnect(start_s: float, end_s: float) -> dict[str, Any]:
    return {
        "startedAtS": start_s,
        "recovered": True,
        "disconnectObserved": True,
        "recoveryS": end_s - start_s,
        "budgetS": 30.0,
        "windowStartS": start_s,
        "windowEndS": end_s,
        "fdsPre": 20,
        "tasksPre": 25,
        "fdsPost": 20,
        "tasksPost": 25,
    }


def test_evaluate_report_passes_small_slope() -> None:
    config = _smoke_config(duration_s=3600.0)
    criteria = soak_driver.evaluate_report(
        config, _hour_of_samples(slope_bytes_per_s=1000.0), []
    )
    # 1000 B/s = 3.4 MiB/h, well under the 50 MiB/h limit.
    assert criteria["rssGrowth"]["status"] == "PASS"
    assert criteria["recovery"]["status"] == "NOT_EVALUATED"


def test_evaluate_report_fails_steep_slope() -> None:
    config = _smoke_config(duration_s=3600.0)
    criteria = soak_driver.evaluate_report(
        config, _hour_of_samples(slope_bytes_per_s=20_000.0), []
    )
    # 20 kB/s ≈ 68.7 MiB/h, over the 50 MiB/h limit.
    assert criteria["rssGrowth"]["status"] == "FAIL"


def test_evaluate_report_excludes_reconnect_window_from_rss_fit() -> None:
    config = _smoke_config(duration_s=3600.0)
    samples = _hour_of_samples(slope_bytes_per_s=1000.0)
    # A 30 MiB allocation burst inside the reconnect window must not move
    # the fit: those samples are excluded.
    for sample in samples:
        if 1800.0 <= sample.t_s <= 1830.0:
            sample.rss_bytes += 30 * 1024 * 1024
    criteria = soak_driver.evaluate_report(
        config, samples, [_one_reconnect(1798.0, 1832.0)]
    )
    assert criteria["rssGrowth"]["status"] == "PASS"
    assert criteria["recovery"]["status"] == "PASS"
    assert criteria["fdsStability"]["checks"][0]["ok"] is True
    assert criteria["tasksStability"]["checks"][0]["ok"] is True


def test_evaluate_report_fails_out_of_tolerance_reconnect() -> None:
    config = _smoke_config(duration_s=3600.0)
    reconnect = _one_reconnect(300.0, 320.0)
    reconnect["fdsPost"] = 30  # +10 fds across one reconnect
    reconnect["tasksPost"] = 31  # +6 tasks
    criteria = soak_driver.evaluate_report(
        config, _hour_of_samples(slope_bytes_per_s=1000.0), [reconnect]
    )
    assert criteria["fdsStability"]["status"] == "FAIL"
    assert criteria["tasksStability"]["status"] == "FAIL"
    assert criteria["fdsStability"]["checks"][0]["delta"] == 10
    assert criteria["tasksStability"]["checks"][0]["delta"] == 6


def test_evaluate_report_short_run_rss_not_evaluated() -> None:
    config = _smoke_config(duration_s=20.0)
    criteria = soak_driver.evaluate_report(
        config,
        _hour_of_samples(slope_bytes_per_s=20_000.0)[:4],
        [],
    )
    assert criteria["rssGrowth"]["status"] == "NOT_EVALUATED"


_CRITERIA = ("rssGrowth", "fdsStability", "tasksStability", "recovery")


def _statuses(**by_name: str) -> dict[str, Any]:
    """Criteria carrying only a status; NOT_EVALUATED unless set."""
    return {n: {"status": by_name.get(n, "NOT_EVALUATED")} for n in _CRITERIA}


def test_verdict_is_incomplete_when_nothing_was_evaluated() -> None:
    assert soak_driver._verdict(_statuses(), None) == soak_driver.VERDICT_INCOMPLETE
    assert soak_driver._verdict({}, None) == soak_driver.VERDICT_INCOMPLETE


@pytest.mark.parametrize("passed", _CRITERIA)
def test_verdict_is_incomplete_when_only_one_criterion_passed(passed: str) -> None:
    criteria = _statuses(**{passed: "PASS"})
    assert soak_driver._verdict(criteria, None) == soak_driver.VERDICT_INCOMPLETE


@pytest.mark.parametrize("unevaluated", _CRITERIA)
def test_verdict_is_incomplete_when_one_criterion_was_not_evaluated(
    unevaluated: str,
) -> None:
    criteria = _statuses(**{n: "PASS" for n in _CRITERIA if n != unevaluated})
    assert soak_driver._verdict(criteria, None) == soak_driver.VERDICT_INCOMPLETE


def test_verdict_passes_when_every_criterion_passed() -> None:
    criteria = _statuses(**dict.fromkeys(_CRITERIA, "PASS"))
    assert soak_driver._verdict(criteria, None) == "PASS"


@pytest.mark.parametrize("failed", _CRITERIA)
@pytest.mark.parametrize("others", ["PASS", "NOT_EVALUATED"])
def test_verdict_fails_on_any_failed_criterion(failed: str, others: str) -> None:
    criteria = _statuses(**(dict.fromkeys(_CRITERIA, others) | {failed: "FAIL"}))
    assert soak_driver._verdict(criteria, None) == "FAIL"


@pytest.mark.parametrize("status", ["PASS", "NOT_EVALUATED"])
def test_verdict_fails_on_a_driver_error(status: str) -> None:
    criteria = _statuses(**dict.fromkeys(_CRITERIA, status))
    assert soak_driver._verdict(criteria, "RuntimeError: boom") == "FAIL"


def test_a_run_that_evaluated_nothing_is_incomplete_not_pass() -> None:
    """The reported defect: 120 s of NOT_EVALUATED used to print PASS."""
    config = _smoke_config(duration_s=120.0)
    criteria = soak_driver.evaluate_report(
        config, _hour_of_samples(slope_bytes_per_s=1000.0)[:4], []
    )
    assert {c["status"] for c in criteria.values()} == {"NOT_EVALUATED"}
    assert soak_driver._verdict(criteria, None) == soak_driver.VERDICT_INCOMPLETE


def test_an_hour_with_a_recovered_reconnect_evaluates_all_four_and_passes() -> None:
    config = _smoke_config(duration_s=3600.0)
    criteria = soak_driver.evaluate_report(
        config,
        _hour_of_samples(slope_bytes_per_s=1000.0),
        [_one_reconnect(1798.0, 1832.0)],
    )
    assert {c["status"] for c in criteria.values()} == {"PASS"}
    assert soak_driver._verdict(criteria, None) == "PASS"


def _fake_report(verdict: str) -> dict[str, Any]:
    criteria = soak_driver.evaluate_report(
        _smoke_config(duration_s=3600.0),
        _hour_of_samples(slope_bytes_per_s=1000.0),
        [_one_reconnect(1798.0, 1832.0)],
    )
    return {"verdict": verdict, "criteria": criteria, "samples": []}


@pytest.mark.parametrize(
    ("verdict", "status"),
    [("PASS", 0), (soak_driver.VERDICT_INCOMPLETE, 1), ("FAIL", 1)],
)
def test_exit_status_is_zero_only_for_a_pass_verdict(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    verdict: str,
    status: int,
) -> None:
    async def _run(config: soak_driver.SoakConfig) -> dict[str, Any]:
        return _fake_report(verdict)

    monkeypatch.setattr(soak_driver, "run_soak", _run)
    assert soak_driver.main(["--report", str(tmp_path / "r.json")]) == status
    assert capsys.readouterr().out.startswith(f"soak {verdict} ")


def _major_faults() -> int:
    """Page reads from disk this process has waited for; 0 where not counted."""
    try:
        import resource
    except ImportError:  # Windows
        return 0
    return resource.getrusage(resource.RUSAGE_SELF).ru_majflt


class _StallWatch:
    """What held the thread that runs the loop (MOR-6908).

    Every red of the short CLI run also logged a silent receive of 6-13 s,
    longer than a controller lease, and nothing said what held the loop. A
    second thread samples this one. A late sample says the whole process was
    not scheduled; samples on time outside ``select`` name the code running.
    The count of major page faults beside each says whether the process was
    reading its own memory back from swap (zero points away from that).
    """

    _STEP_S = 0.5
    _REPORT_AFTER_S = 3.0

    def __init__(self) -> None:
        self.findings: list[str] = []
        self._stop = threading.Event()

    def __enter__(self) -> "_StallWatch":
        self._thread = threading.Thread(
            target=self._run, args=(threading.get_ident(),), daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self, ident: int) -> None:
        last = time.monotonic()
        busy_since: float | None = None
        faults = busy_faults = _major_faults()
        while not self._stop.wait(self._STEP_S):
            now = time.monotonic()
            seen = _major_faults()
            if now - last >= self._REPORT_AFTER_S:
                self.findings.append(
                    f"no thread ran for {now - last:.1f}s"
                    f" ({seen - faults} major faults)"
                )
            last, faults = now, seen
            frame = sys._current_frames().get(ident)
            if frame is None or frame.f_code.co_name == "select":
                busy_since = None
                continue
            if busy_since is None:
                busy_since, busy_faults = now, seen
            if now - busy_since >= self._REPORT_AFTER_S:
                stack = "".join(traceback.format_stack(frame, limit=12))
                self.findings.append(
                    f"busy {now - busy_since:.1f}s"
                    f" ({seen - busy_faults} major faults) in:\n{stack}"
                )
                busy_since = None


def test_cli_exits_non_zero_for_a_run_too_short_to_evaluate_anything(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The real stack for 3 s at the default cadences: no reconnect, no RSS fit.

    The multi-session TX cycle that starts at once is allowed to finish, so
    its criterion may be evaluated; every other criterion is not.
    """
    report_path = tmp_path / "r.json"
    with _StallWatch() as watch:
        status = soak_driver.main(["--duration", "3", "--report", str(report_path)])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    statuses = {key: c["status"] for key, c in report["criteria"].items()}
    tx_sessions = statuses.pop("txSessions")
    assert tx_sessions in ("PASS", "NOT_EVALUATED"), (
        report["criteria"]["txSessions"],
        watch.findings,
    )
    assert set(statuses.values()) == {"NOT_EVALUATED"}, report["criteria"]
    assert report["error"] is None
    assert report["verdict"] == soak_driver.VERDICT_INCOMPLETE
    assert capsys.readouterr().out.startswith("soak INCOMPLETE ")
    assert status == 1


def test_state_connection_status_reads_live_rig_connected() -> None:
    body: dict[str, Any] = {"connection": {"rigConnected": True}}
    assert soak_driver._state_connection_status(body) == "connected"
    disconnected = soak_driver._state_connection_status(
        {"connection": {"rigConnected": False}}
    )
    assert disconnected == "disconnected"
    assert soak_driver._state_connection_status({}) is None
    assert soak_driver._state_connection_status({"connection": None}) is None
    assert soak_driver._state_connection_status({"connection": {}}) is None


async def test_sampler_merges_runtime_process_fields_per_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime ``process`` fields win per field; gaps fill driver-side.

    PR #4044 names ``openFds`` (not ``fds``) and reports a null
    ``rssBytes`` where the platform has no ``/proc/self/statm`` (macOS):
    a whole-block switch would silently turn the FD and RSS criteria
    into NOT_EVALUATED there.
    """
    sampler = soak_driver.ProcessMetricsSampler(object(), "http://127.0.0.1:1")

    async def _runtime() -> dict[str, Any] | None:
        return {"process": {"rssBytes": None, "openFds": 41, "asyncioTasks": 9}}

    async def _status() -> str | None:
        return "connected"

    async def _driver_side(pid: int) -> tuple[int | None, int | None]:
        assert pid > 0
        return (111 * 1024 * 1024, 50)

    monkeypatch.setattr(sampler, "fetch_runtime", _runtime)
    monkeypatch.setattr(sampler, "fetch_connection_status", _status)
    monkeypatch.setattr(soak_driver, "_driver_side_process_metrics", _driver_side)
    monkeypatch.setattr(soak_driver, "_server_asyncio_task_count", lambda: 7)

    sample = await sampler.sample(1.5)
    assert sample.rss_bytes == 111 * 1024 * 1024  # runtime null → driver-side
    assert sample.fds == 41  # runtime openFds
    assert sample.asyncio_tasks == 9  # runtime asyncioTasks
    assert sample.connection == "connected"


async def test_sampler_falls_back_fully_without_runtime_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sampler = soak_driver.ProcessMetricsSampler(object(), "http://127.0.0.1:1")

    async def _runtime() -> dict[str, Any] | None:
        return {}  # this head's runtime document has no process object

    async def _status() -> str | None:
        return None

    async def _driver_side(pid: int) -> tuple[int | None, int | None]:
        return (222 * 1024 * 1024, 60)

    monkeypatch.setattr(sampler, "fetch_runtime", _runtime)
    monkeypatch.setattr(sampler, "fetch_connection_status", _status)
    monkeypatch.setattr(soak_driver, "_driver_side_process_metrics", _driver_side)
    monkeypatch.setattr(soak_driver, "_server_asyncio_task_count", lambda: 33)

    sample = await sampler.sample(2.5)
    assert sample.rss_bytes == 222 * 1024 * 1024
    assert sample.fds == 60
    assert sample.asyncio_tasks == 33
    assert sample.connection is None


async def test_driver_side_metrics_tolerate_a_missing_ps_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A None ``ps`` result must leave the RSS field None, not raise.

    ``_ps_output`` returns None on OSError or its 10 s timeout; the
    old ``int(out.strip())`` then raised AttributeError, which the
    best-effort suppression around the parse did not cover — in the
    metrics loop the sample was silently dropped, and inside
    ``_stability_probe`` the exception propagated, the cycle recorded
    "cycle raised", and the recovery criterion falsely failed
    (reproduced on macOS). ``_statm_rss_bytes`` is forced to None so
    the ``ps`` fallback also runs on Linux, where ``/proc`` answers.
    """

    async def _no_ps(args: list[str]) -> str | None:
        return None

    monkeypatch.setattr(soak_driver, "_statm_rss_bytes", lambda pid: None)
    monkeypatch.setattr(soak_driver, "_ps_output", _no_ps)

    rss, _fds = await soak_driver._driver_side_process_metrics(999999)

    assert rss is None


class _BlockingPsProcess:
    """A fake ``ps`` child that never finishes and records its teardown."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = False

    async def communicate(self) -> tuple[bytes, None]:
        self.entered = True
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def kill(self) -> None:
        self.calls.append("kill")

    async def wait(self) -> None:
        self.calls.append("wait")


async def test_ps_output_kills_and_reaps_its_child_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled sample must not leak its ps child (MOR-3575).

    The settle window's timeout can cancel a sample that is inside
    ``_ps_output``; the child is killed and reaped before the
    cancellation propagates. RED on the pre-fix helper: the cancel
    propagated straight through and these kill/reap assertions failed.
    """

    async def _spawn_ps(*args: Any, **kwargs: Any) -> _BlockingPsProcess:
        return proc

    proc = _BlockingPsProcess()
    monkeypatch.setattr(soak_driver.asyncio, "create_subprocess_exec", _spawn_ps)
    task = asyncio.create_task(soak_driver._ps_output(["-o", "rss="]))
    await await_until(
        lambda: proc.entered, description="the ps child reaching communicate()"
    )
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.calls == ["kill", "wait"]


async def test_soak_smoke_report_shape_and_incomplete_verdict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # MOR-7081: a red run must show how the forced reconnect spent its budget.
    caplog.set_level(logging.INFO, logger="rigplane.runtime._control_phase")
    caplog.set_level(logging.INFO, logger="soak")
    report = await soak_driver.run_soak(_smoke_config())

    # 20 s cannot fit the RSS slope (below), so the other three criteria
    # pass and the run still does not certify.
    # MOR-5212: one FAIL in a loaded full run named no criterion; print them so the next
    # one is diagnosable.
    assert report["verdict"] == soak_driver.VERDICT_INCOMPLETE, json.dumps(
        {
            "error": report["error"],
            "criteria": {
                name: {
                    key: value for key, value in criterion.items() if key != "samples"
                }
                for name, criterion in report["criteria"].items()
            },
            "reconnects": report["reconnects"],
        },
        default=str,
    )
    assert report["error"] is None
    assert report["criteria"]["recovery"]["status"] == "PASS"
    # The verdict follows from the report's own criteria and error.
    verdict = soak_driver._verdict(report["criteria"], report["error"])
    assert verdict == soak_driver.VERDICT_INCOMPLETE
    assert report["schemaVersion"] == 1
    assert report["durationConfiguredS"] == 20.0
    assert report["durationActualS"] >= 20.0

    counts = report["counts"]
    assert counts["tunes"] >= 5
    assert counts["modeChanges"] >= 3
    assert counts["rigctldReplays"] >= 2
    assert counts["forcedReconnects"] >= 1
    assert counts["stateWsMessages"] >= 1
    assert counts.get("wsDrops", 0) == 0  # absent key = no drop counted

    recovery = report["criteria"]["recovery"]
    assert recovery["unrecovered"] == 0
    assert recovery["forced"] >= 1
    assert recovery["budgetS"] == 25.0

    fds = report["criteria"]["fdsStability"]
    assert fds["status"] == "PASS"
    assert fds["tolerance"] == 0  # the owned-socket population compares exactly
    assert fds["checks"], "expected at least one completed reconnect check"
    assert all(check["ok"] for check in fds["checks"])

    tasks = report["criteria"]["tasksStability"]
    assert tasks["status"] == "PASS"
    assert tasks["tolerance"] == 2  # the reconnect's task-rebuild bound
    assert tasks["checks"], "expected at least one completed reconnect check"

    rss = report["criteria"]["rssGrowth"]
    # 20 s of operation is under the criterion's noise floor: the fit
    # span (>= 600 s) gate must report NOT_EVALUATED rather than guess.
    assert rss["status"] == "NOT_EVALUATED"
    assert rss["limitBytesPerHour"] == RSS_LIMIT
    assert rss["samplesFitted"] >= 2

    assert all(entry["disconnectObserved"] is True for entry in report["reconnects"])

    samples = report["samples"]
    assert len(samples) >= 10
    assert all(sample["rssBytes"] is not None for sample in samples)
    assert all(sample["fds"] is not None for sample in samples)
    assert all(sample["asyncioTasks"] is not None for sample in samples)


@pytest.mark.realtime(reason="a real server and radio link cross a real run deadline")
# A spinning loop starves the event loop, and with it the wait_for below.
@pytest.mark.timeout(120, method="thread")
async def test_soak_completes_when_reconnect_cycle_outlives_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cycle running past the deadline must not wedge the run.

    Past the deadline the periodic loops' capped wait goes negative and
    the not-due ``continue`` used to run without a single await — with
    the radio disconnected the tune/mode/rigctld actions also returned
    without awaiting — freezing the event loop so the in-flight cycle
    could never finish and no report was produced (reproduced on the
    test host: a 20 s run with ``fault_drop=1.0`` and a 25 s budget
    never returned and was killed externally). Here a real connect runs
    under ``fault_drop=1.0``. The cycle counts as in flight from before the
    periodic loops start and ends only after the deadline, so a stalled host
    cannot end them before the cycle crosses it.
    """
    duration_s = 8.0
    finished: list[float] = []
    wait_ready = soak_driver.SoakDriver._wait_ready
    inner = soak_driver.SoakDriver._reconnect_cycle_inner

    async def ready_with_a_cycle(driver: soak_driver.SoakDriver, *args: Any) -> bool:
        ready = await wait_ready(driver, *args)
        driver._cycle_active = True
        return ready

    async def cycle_at_once(driver: soak_driver.SoakDriver) -> None:
        async with driver._exclusive:
            await driver._reconnect_cycle()

    async def past_the_deadline(driver: soak_driver.SoakDriver) -> None:
        await asyncio.sleep(max(0.0, duration_s - driver._elapsed()))
        await inner(driver)
        finished.append(driver._elapsed())

    monkeypatch.setattr(soak_driver.SoakDriver, "_wait_ready", ready_with_a_cycle)
    monkeypatch.setattr(soak_driver.SoakDriver, "_reconnect_loop", cycle_at_once)
    monkeypatch.setattr(
        soak_driver.SoakDriver, "_reconnect_cycle_inner", past_the_deadline
    )
    report = await asyncio.wait_for(
        soak_driver.run_soak(_smoke_config(duration_s=duration_s, fault_drop=1.0)),
        timeout=90.0,
    )

    [finished_s] = finished
    assert finished_s >= duration_s
    assert report["counts"]["forcedReconnects"] == 1
    assert report["verdict"] in ("PASS", "FAIL", soak_driver.VERDICT_INCOMPLETE)


async def test_soak_recovery_criterion_fails_when_connect_is_suppressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recovery criterion has teeth against a dead connect endpoint.

    The mutation suppresses only ``POST /api/v1/radio/connect``; the
    disconnect half is untouched, and no blackout is injected
    (``fault_drop=0.0``). The criterion measures the whole stack
    returning to CONNECTED — the driver's connect POST or the stack's
    own recovery, whichever comes first: after an operator disconnect
    the radio's CI-V watchdog soft-reconnects on its own roughly 8 s
    later (measured 7.6 s on the test host; ``rigplane.runtime.radio``
    logs ``force_cleanup_civ`` followed by ``soft_reconnect: control
    transport gone, doing full connect``). The 5 s budget sits below
    that self-recovery time but above the driver-POST recovery of the
    unmutated stack (measured on the test host: suppressed run
    unrecovered at 6.45 s with a FAIL verdict; unmutated run recovered
    in 2.47 s, PASS), so removing the monkeypatch turns this test RED
    while the mutation fails it. A ``fault_drop=1.0`` variant would
    detect nothing: under the 3 s blackout even a working connect
    recovers only after ~16 s, so the 5 s budget fails the unmutated
    run too.
    """
    real = soak_driver.SoakDriver._post_radio_control

    async def _drop_connect(
        self: soak_driver.SoakDriver, action: str, timeout_s: float = 10.0
    ) -> bool:
        if action == "connect":
            return False
        return await real(self, action, timeout_s=timeout_s)  # type: ignore[arg-type]

    monkeypatch.setattr(soak_driver.SoakDriver, "_post_radio_control", _drop_connect)
    report = await soak_driver.run_soak(
        _smoke_config(reconnect_budget_s=5.0, fault_drop=0.0)
    )

    assert report["criteria"]["recovery"]["unrecovered"] >= 1
    assert report["verdict"] == "FAIL"


async def test_soak_counts_a_disconnect_that_never_happened_as_unrecovered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disconnect that never happened must not count as recovered.

    The mutation suppresses only ``POST /api/v1/radio/disconnect``: the
    radio never leaves CONNECTED, so a cycle that only checks "connect
    done + state connected" would report the recovery of a disconnect
    that never occurred. The cycle must record ``disconnectObserved``
    false and count the reconnect as unrecovered, failing the verdict.
    """
    real = soak_driver.SoakDriver._post_radio_control

    async def _drop_disconnect(
        self: soak_driver.SoakDriver, action: str, timeout_s: float = 10.0
    ) -> bool:
        if action == "disconnect":
            return False
        return await real(self, action, timeout_s=timeout_s)  # type: ignore[arg-type]

    monkeypatch.setattr(soak_driver.SoakDriver, "_post_radio_control", _drop_disconnect)
    report = await soak_driver.run_soak(_smoke_config(duration_s=26.0))

    assert report["reconnects"], "expected at least one forced reconnect cycle"
    first = report["reconnects"][0]
    assert first["disconnectObserved"] is False
    assert first["recovered"] is False
    assert report["criteria"]["recovery"]["unrecovered"] >= 1
    assert report["verdict"] == "FAIL"


async def test_soak_report_written_when_a_stop_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A teardown failure must not cost the report and its verdict.

    ``run_soak`` used to write the report only after
    ``stack.aclose()``; an exception from any ``stop()`` there
    replaced the verdict line and the report file with a traceback.
    The report is now written inside the same ``finally``, before the
    teardown. Here the simulator's ``stop()`` performs its real
    cleanup and then raises, and the report file must still exist
    with a verdict.
    """
    report_path = tmp_path / "soak-report.json"
    real_sim_stop = soak_driver.MockIcomRadio.stop

    async def _stop_then_raise(self: soak_driver.MockIcomRadio) -> None:
        await real_sim_stop(self)
        raise RuntimeError("simulator stop reported a failure")

    monkeypatch.setattr(soak_driver.MockIcomRadio, "stop", _stop_then_raise)

    with pytest.raises(RuntimeError):
        await soak_driver.run_soak(
            _smoke_config(duration_s=6.0, report_path=str(report_path))
        )

    report = json.loads(report_path.read_text(encoding="utf-8"))
    # 6 s is below the first forced reconnect (8 s) and the RSS fit floor.
    assert report["verdict"] == soak_driver.VERDICT_INCOMPLETE
    assert report["durationConfiguredS"] == 6.0


# One missed control ping: the next one lands a whole ``PING_PERIOD`` late.
# The simulator constructor's accelerated hold is one ping period, so it
# cannot survive this stall; the recorded IC-7610 hold is 85 s.
_LATE_PING_S = 2 * PING_PERIOD
# How long the radio keeps delaying the client's control datagrams, from
# the first one it sees after the stall begins: four pings' worth, so the
# pings are caught whatever the ping phase when the stall begins.
_STALL_S = _LATE_PING_S
# Bound for the client's own logout to reach the radio over loopback at the
# teardown: a stuck run's limit, not the expected wait.
_RELEASE_BOUND_S = 10.0


class _LateControlPings:
    """Delays the stack's control datagrams at the simulator's door.

    From :meth:`close` the simulator's fault plan holds each control
    datagram the client sends for ``_LATE_PING_S`` — a ping that lands
    late on the wire, as it does on a descheduled runner — for the first
    ``_STALL_S`` of them; then the stream passes through untouched again.
    The delayed datagrams keep their order, and nothing else about the
    link changes.
    """

    def __init__(self) -> None:
        self.sim: soak_driver.MockIcomRadio | None = None
        self.closed_at_s: float | None = None
        self.logins_at_close = 0
        self.held_at_close = False
        # Settles with why the recovered session ended next: the client's
        # own logout at the teardown, or the radio dropping it.
        self.release: asyncio.Task[str | None] | None = None
        self.rule = FaultRule(
            delay_s=_LATE_PING_S, preserve_order=True, duration_s=_STALL_S
        )
        self.plan = FaultPlan(control_from_client=self.rule)

    def close(self, sim: soak_driver.MockIcomRadio, *, elapsed_s: float) -> None:
        self.sim = sim
        self.closed_at_s = elapsed_s
        self.logins_at_close = sim.login_count
        self.held_at_close = sim.session_held
        # Named with the driver's own prefix so the soak's task probe does
        # not count the observer as the stack's.
        self.release = asyncio.create_task(
            sim.wait_session_released(),
            name=soak_driver._DRIVER_TASK_PREFIX + "late-ping-release",
        )
        # ``_reconnect_cycle`` clears ``sim.fault_plan`` in a ``finally`` as
        # soon as this connect returns; the plan goes in on the next loop
        # pass, after that and before the settle that follows it.
        asyncio.get_running_loop().call_soon(self._install)

    def _install(self) -> None:
        assert self.sim is not None
        self.sim.fault_plan = self.plan

    async def await_release(self) -> None:
        """Let the client's own logout land before the radio goes away."""
        release = self.release
        if release is not None and not release.done():
            await await_until(
                release.done,
                _RELEASE_BOUND_S,
                description="the client's logout to release the session",
            )

    def stop(self) -> None:
        """What a run that ended early may leave behind."""
        if self.release is not None and not self.release.done():
            self.release.cancel()


async def test_soak_keeps_the_session_through_a_late_control_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-5229: the soak's simulator holds the session like a real radio.

    ``test_soak_smoke_report_shape_and_incomplete_verdict`` failed on a
    loaded CI runner (FAIL, not INCOMPLETE): the stack's CI-V data watchdog
    escalated to a full reconnect mid-window ("control session dead:
    reject") and the post probe sampled the stack during its own teardown
    (fds 12 -> 10, tasks 34 -> 25). A reject needs a retired simulator
    token, and the one client-independent path to it is the dead-session
    hold expiring. The soak built its simulator with the constructor's
    accelerated 0.5 s hold — one ``PING_PERIOD`` — so one late control ping
    let it expire; the real IC-7610 holds a dead client's session for
    83.4-85.9 s (MOR-3391). MOR-4946 is the same defect in the fixtures.

    Forced order, mid-window right after the forced reconnect recovered:
    every control datagram the client sends is held at the simulator for
    ``_LATE_PING_S``, so the next ping refreshes the hold that late. The
    loop fires its timers in order: with a 0.5 s hold the expiry timer
    (armed by the last refresh) runs before the stall ends and the radio
    drops a live, pinging client (RED: the session ends in
    ``keepalive_timeout``; a one-period hold has no margin anyway, so the
    forced RED may already fire at the recovery before the stall, when the
    next ping lands milliseconds behind the expiry). With the recorded
    hold the late ping re-arms it and nothing happens: the session ends
    only at the client's own logout, the stack never logs in again, and
    the stability checks pass.
    """
    gate = _LateControlPings()
    real_connect = soak_driver.SoakDriver._do_connect_until_recovered
    real_sim_stop = soak_driver.MockIcomRadio.stop

    async def _connect_then_late_ping(
        self: soak_driver.SoakDriver, deadline_s: float
    ) -> bool:
        recovered = await real_connect(self, deadline_s)  # type: ignore[arg-type]
        if recovered and gate.sim is None:
            gate.close(self._sim, elapsed_s=self._elapsed())
        return recovered

    async def _stop_after_release(self: soak_driver.MockIcomRadio) -> None:
        # The stack disconnects the client and then stops the simulator.
        # The logout is a datagram the radio handles only when it is
        # delivered, so let it land before the sockets close.
        try:
            await gate.await_release()
        finally:
            await real_sim_stop(self)

    monkeypatch.setattr(
        soak_driver.SoakDriver, "_do_connect_until_recovered", _connect_then_late_ping
    )
    monkeypatch.setattr(soak_driver.MockIcomRadio, "stop", _stop_after_release)
    try:
        report = await soak_driver.run_soak(_smoke_config())
    finally:
        gate.stop()
    sim = gate.sim
    assert sim is not None and gate.closed_at_s is not None
    # Every control datagram in the window is delayed, pings included.
    assert gate.rule.matched >= 1, "the stall delayed no control datagram"
    first = report["reconnects"][0]
    assert first["recovered"]
    assert first["windowStartS"] <= gate.closed_at_s <= first["windowEndS"], (
        "the late ping must land inside the reconnect window"
    )
    # The window closed and its last delayed datagram landed inside the
    # run: the first datagram comes within a ping period of the close.
    stall_end_s = gate.closed_at_s + PING_PERIOD + _STALL_S + _LATE_PING_S
    assert stall_end_s < report["durationActualS"], (
        "the stall never ended inside the run"
    )

    # The radio never dropped the recovered session: it ended at the
    # client's own logout, and the stack never logged in again on its own.
    release = gate.release
    assert release is not None and release.done(), "the session never ended"
    assert release.result() in sim.CLIENT_END_REASONS, release.result()
    # An observer that starts on an unheld radio settles with an earlier
    # release's reason, so the reason above is about this session only
    # when one was held as the stall began.
    assert gate.held_at_close, "no session was held when the stall began"
    assert sim.login_count == gate.logins_at_close

    # So the post probe compared two steady states.
    assert report["error"] is None
    for name in ("fdsStability", "tasksStability"):
        criterion = report["criteria"][name]
        assert criterion["status"] == "PASS", criterion
    assert report["verdict"] != "FAIL"


# ---------------------------------------------------------------------------
# MOR-3538: the multi-session TX scenario
# ---------------------------------------------------------------------------


def test_evaluate_tx_sessions_statuses() -> None:
    passed = soak_driver.evaluate_tx_sessions(4, [])
    failed = soak_driver.evaluate_tx_sessions(4, [f"cut: v{i}" for i in range(30)])
    none = soak_driver.evaluate_tx_sessions(0, [])
    assert (passed["status"], none["status"], failed["status"]) == (
        "PASS",
        "NOT_EVALUATED",
        "FAIL",
    )
    assert failed["violationCount"] == 30 and len(failed["violations"]) == 20
    assert soak_driver._verdict({"txSessions": failed}, None) == "FAIL"
    assert soak_driver._verdict({"txSessions": none}, None) == (
        soak_driver.VERDICT_INCOMPLETE
    )


async def test_soak_multi_session_tx_passes_in_every_end_mode_beside_a_reconnect() -> (
    None
):
    """Four cycles cover unkey, delete, cut and a silent holder; a forced
    reconnect in the same run keeps the FD and task criteria passing."""
    report = await soak_driver.run_soak(
        _smoke_config(
            duration_s=34.0,
            tx_sessions_interval_s=1.0,
            reconnect_interval_s=16.0,
            reconnect_budget_s=25.0,
        )
    )
    tx = report["criteria"]["txSessions"]
    assert tx["violations"] == [] and tx["status"] == "PASS", tx
    assert tx["cycles"] >= 4
    counts = report["counts"]
    for mode in ("unkey", "delete", "cut", "half_open"):
        assert counts[f"txSessionCycles.{mode}"] >= 1, counts
    assert report["error"] is None
    for key in ("recovery", "fdsStability", "tasksStability"):
        assert report["criteria"][key]["status"] == "PASS", report["criteria"][key]
    assert report["verdict"] == soak_driver.VERDICT_INCOMPLETE


async def test_soak_multi_session_tx_waits_out_a_release_before_the_simultaneous_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pair refused because a release is still owed is not a broken invariant.

    MOR-5541: back-to-back cycles (a run too short for the TX interval) met
    the previous transmission's release still in progress on a loaded host,
    both keys were refused with ``release_in_progress``, and the criterion
    reported FAIL. The server's answer to that refusal is replayed here.
    """
    real_command = soak_driver._TxSessionClient.command
    refused: list[str] = []

    async def command(
        self: soak_driver._TxSessionClient,
        name: str,
        timeout_s: float = 10.0,
        *,
        params: dict[str, Any] | None = None,
    ) -> bool:
        if name == "ptt_on" and len(refused) < 2:
            refused.append(name)
            self.refusal_code = "release_in_progress"
            return False
        return await real_command(self, name, timeout_s, params=params)

    monkeypatch.setattr(soak_driver._TxSessionClient, "command", command)
    report = await soak_driver.run_soak(
        _smoke_config(duration_s=6.0, tx_sessions_interval_s=100.0)
    )
    assert len(refused) == 2, refused
    tx = report["criteria"]["txSessions"]
    assert tx["violations"] == [] and tx["status"] == "PASS", tx


async def test_soak_multi_session_tx_keeps_both_leases_alive_while_the_pair_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait for an owed release can outlast a lease; neither session may expire.

    MOR-5541: the release debt of a slow TX readback runs to about 10 s while a
    lease lasts 6 s. Here the lease is 2.4 s and the pair is refused for 3.2 s
    (sixteen rounds), so a session that is not renewed during the wait expires
    and the cycle would report a violation for a release that did clear.
    The margins are wide on purpose: the holder's last beat is at most 0.8 s old when
    it stops, so its lease still has about 1.6 s left for a hold of 0.2 s.

    MOR-6285: the lease here counts only the time the event loop was running. A CI
    runner that stood still for longer than this short lease expired the waiting
    session and failed a later cycle, which says nothing about the pair's wait.
    """
    loop = asyncio.get_running_loop()
    running_s = 0.0
    tick_s = 0.05

    def tick() -> None:
        # One step per turn of the timer, however late it fires: a stalled
        # loop adds one step, not the length of the stall.
        nonlocal running_s, ticker
        running_s += tick_s
        ticker = loop.call_later(tick_s, tick)

    ticker = loop.call_later(tick_s, tick)
    real_init = soak_driver.ControllerAuthority.__init__

    def init(self: Any, **kwargs: Any) -> None:
        real_init(self, clock=lambda: running_s, **kwargs)

    monkeypatch.setattr(soak_driver.ControllerAuthority, "__init__", init)
    monkeypatch.setattr(soak_driver.ControllerAuthority, "TTL_MS", 2400)
    monkeypatch.setattr(soak_driver.ControllerAuthority, "HEARTBEAT_MS", 800)
    monkeypatch.setattr(soak_driver, "TX_HOLD_S", 0.2)
    real_command = soak_driver._TxSessionClient.command
    refused: list[str] = []

    async def command(
        self: soak_driver._TxSessionClient,
        name: str,
        timeout_s: float = 10.0,
        *,
        params: dict[str, Any] | None = None,
    ) -> bool:
        if name == "ptt_on" and len(refused) < 32:
            refused.append(name)
            self.refusal_code = "release_in_progress"
            return False
        return await real_command(self, name, timeout_s, params=params)

    monkeypatch.setattr(soak_driver._TxSessionClient, "command", command)
    try:
        report = await soak_driver.run_soak(
            _smoke_config(duration_s=10.0, tx_sessions_interval_s=100.0)
        )
    finally:
        ticker.cancel()
    assert len(refused) == 32, refused
    tx = report["criteria"]["txSessions"]
    assert tx["violations"] == [] and tx["status"] == "PASS", tx


async def test_soak_multi_session_tx_fails_when_a_silent_holder_keeps_the_transmitter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder that stops renewing must lose the transmitter: with the lease
    made effectively endless, the silent-holder cycle reports it."""
    from rigplane.runtime.controller_authority import ControllerAuthority

    monkeypatch.setattr(ControllerAuthority, "TTL_MS", 3_600_000)
    monkeypatch.setattr(soak_driver, "_TX_END_MODES", ("half_open",))
    monkeypatch.setattr(soak_driver, "TX_OFF_BUDGET_S", 3.0)
    report = await soak_driver.run_soak(
        _smoke_config(duration_s=6.0, tx_sessions_interval_s=100.0)
    )
    tx = report["criteria"]["txSessions"]
    assert tx["status"] == "FAIL", tx
    assert any("TX still on" in v and "half_open" in v for v in tx["violations"]), tx
    assert report["verdict"] == "FAIL"


@pytest.mark.parametrize("mode", ["unkey", "cut", "half_open"])
async def test_soak_multi_session_tx_fails_when_a_session_outlives_its_channel(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A session whose primary channel is gone must end at once, not at its
    lease: with the channel's detach made a no-op the cycle reports a leak.

    The pinned signal is the other session's final-close leak, identical
    in every mode: the close-time renew gives its still-open link a full
    lease, and the sabotaged close leaves it past the check window, which
    the cycle must report. In ``cut`` and ``half_open`` the holder's own
    lease also runs out mid-cycle while the driver waits out the TX
    release. ``delete`` is excluded as a scoping choice: its HTTP DELETE
    ends the holder's session through ``release``, bypassing ``detach``,
    so the mode adds no signal beyond the common one. The violation must
    come from this mode's own cycle.
    """
    from rigplane.runtime.controller_authority import ControllerAuthority

    monkeypatch.setattr(ControllerAuthority, "detach", lambda self, ticket: None)
    monkeypatch.setattr(soak_driver, "_TX_END_MODES", (mode,))
    report = await soak_driver.run_soak(
        _smoke_config(duration_s=6.0, tx_sessions_interval_s=100.0)
    )
    tx = report["criteria"]["txSessions"]
    assert tx["status"] == "FAIL", tx
    assert any(
        v.startswith(f"{mode}: ") and "left after the cycle" in v
        for v in tx["violations"]
    ), tx


# MOR-5260: finishing the open TX round past the deadline
# ---------------------------------------------------------------------------


def _set_soak_clock_at_readiness(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> None:
    """Control the operated window while socket I/O and TX timers use real time."""
    real_wait_ready = soak_driver.SoakDriver._wait_ready

    async def wait_ready(self: soak_driver.SoakDriver, timeout_s: float) -> bool:
        ready = await real_wait_ready(self, timeout_s)
        if ready:
            monkeypatch.setattr(self, "_elapsed", clock)
        return ready

    monkeypatch.setattr(soak_driver.SoakDriver, "_wait_ready", wait_ready)


@pytest.mark.timeout(90, method="thread")
async def test_soak_deadline_completion_fails_a_sabotaged_open_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown detects a real session leak when no TX ran in the window."""
    config = _smoke_config(duration_s=6.0, tx_sessions_interval_s=100.0)
    clock = VirtualClock()
    _set_soak_clock_at_readiness(monkeypatch, clock)
    monkeypatch.setattr(ControllerAuthority, "detach", lambda self, ticket: None)
    monkeypatch.setattr(soak_driver, "_TX_END_MODES", ("unkey",))
    parked = asyncio.Event()
    periodic_stopped = asyncio.Event()
    cycle_starts: list[tuple[float, bool]] = []
    real_once = soak_driver.SoakDriver._tx_sessions_once
    real_cycle = soak_driver.SoakDriver._tx_sessions_cycle

    async def gated_once(self: soak_driver.SoakDriver) -> None:
        if not parked.is_set():
            parked.set()
            clock.advance(config.duration_s + 1.0)
            try:
                await asyncio.Event().wait()
            finally:
                periodic_stopped.set()
        await real_once(self)

    async def recording_cycle(self: soak_driver.SoakDriver, mode: str) -> list[str]:
        cycle_starts.append((self._elapsed(), periodic_stopped.is_set()))
        return await real_cycle(self, mode)

    monkeypatch.setattr(soak_driver.SoakDriver, "_tx_sessions_once", gated_once)
    monkeypatch.setattr(soak_driver.SoakDriver, "_tx_sessions_cycle", recording_cycle)
    report = await asyncio.wait_for(
        soak_driver.run_soak(config),
        timeout=90.0,
    )
    assert cycle_starts == [(config.duration_s + 1.0, True)]
    tx = report["criteria"]["txSessions"]
    assert tx["status"] == "FAIL", tx
    assert any("left after the cycle" in v for v in tx["violations"]), tx
    assert report["verdict"] == "FAIL"


@pytest.mark.timeout(90, method="thread")
@pytest.mark.parametrize(
    "modes", [soak_driver._TX_END_MODES, ("unkey",)], ids=["partial", "certified"]
)
async def test_soak_deadline_completion_finishes_a_partial_round_but_leaves_a_certified_run_alone(
    monkeypatch: pytest.MonkeyPatch,
    modes: tuple[str, ...],
) -> None:
    """Finish exactly the unrun modes after the first cycle closes the window."""
    config = _smoke_config(duration_s=6.0, tx_sessions_interval_s=100.0)
    clock = VirtualClock()
    _set_soak_clock_at_readiness(monkeypatch, clock)
    monkeypatch.setattr(soak_driver, "_TX_END_MODES", modes)
    cycle_starts: list[tuple[str, float]] = []
    real_cycle = soak_driver.SoakDriver._tx_sessions_cycle

    async def recording_cycle(self: soak_driver.SoakDriver, mode: str) -> list[str]:
        started_at = self._elapsed()
        problems = await real_cycle(self, mode)
        cycle_starts.append((mode, started_at))
        if len(cycle_starts) == 1:
            clock.advance(config.duration_s + 1.0)
        return problems

    monkeypatch.setattr(soak_driver.SoakDriver, "_tx_sessions_cycle", recording_cycle)
    report = await asyncio.wait_for(
        soak_driver.run_soak(config),
        timeout=90.0,
    )
    tx = report["criteria"]["txSessions"]
    assert tx["status"] == "PASS", tx
    assert tx["cycles"] == len(modes), tx
    assert sorted(mode for mode, _ in cycle_starts) == sorted(modes)
    assert [elapsed for _, elapsed in cycle_starts] == [0.0] + [
        config.duration_s + 1.0
    ] * (len(modes) - 1)


@pytest.mark.timeout(10, method="thread")
async def test_soak_shutdown_completion_is_bounded_and_records_a_failure(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
) -> None:
    """A controller that stalls on open yields a FAIL after 60 virtual seconds."""
    driver = soak_driver.SoakDriver(
        _smoke_config(tx_sessions_interval_s=100.0),
        "http://127.0.0.1:1",
        "127.0.0.1:1",
        SimpleNamespace(ptt_on=False),
    )
    driver._connection_state = "connected"
    entered = asyncio.Event()
    stalled = asyncio.Event()

    async def stalling_open(self: soak_driver._TxSessionClient) -> None:
        entered.set()
        await stalled.wait()

    async def periodic() -> None:
        await stalled.wait()

    monkeypatch.setattr(soak_driver._TxSessionClient, "open", stalling_open)
    periodic_task = asyncio.create_task(periodic())
    completion = asyncio.create_task(driver._finish_tx_at_shutdown(periodic_task))
    try:
        await virtual_clock.elapse(0)
        assert entered.is_set()
        assert periodic_task.cancelled()
        await virtual_clock.elapse(59.0)
        assert not completion.done()
        await virtual_clock.elapse(2.0)
        assert completion.done(), "TX completion outlived its shutdown bound"
        completion.result()
    finally:
        completion.cancel()
        periodic_task.cancel()
        await asyncio.gather(completion, periodic_task, return_exceptions=True)
    report = driver._build_report()
    tx = report["criteria"]["txSessions"]
    assert tx["status"] == "FAIL" and tx["cycles"] == 0, tx
    (violation,) = tx["violations"]
    assert violation.startswith("completion: "), tx
    assert report["verdict"] == "FAIL"


@pytest.mark.timeout(90, method="thread")
async def test_soak_cancelling_during_deadline_completion_finishes_driver_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling while the shutdown completion awaits a TX cycle must still
    cancel and gather the background loops: no driver-owned task survives."""
    config = _smoke_config(duration_s=6.0, tx_sessions_interval_s=100.0)
    clock = VirtualClock(start=config.duration_s + 1.0)
    _set_soak_clock_at_readiness(monkeypatch, clock)
    live_driver_tasks: set[asyncio.Task[Any]] = set()

    async def gated_cycle(self: soak_driver.SoakDriver, mode: str) -> list[str]:
        assert self._elapsed() > config.duration_s
        live_driver_tasks.update(
            task for task in asyncio.all_tasks() if task.get_name().startswith("soak-")
        )
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the cancellation unwinds the wait")

    monkeypatch.setattr(soak_driver.SoakDriver, "_tx_sessions_cycle", gated_cycle)
    run_task = asyncio.create_task(soak_driver.run_soak(config))
    try:
        await await_until(
            lambda: bool(live_driver_tasks) or run_task.done(),
            timeout=30.0,
            description="shutdown to enter the stalled TX cycle",
        )
        assert not run_task.done(), "soak exited before TX completion"
    finally:
        run_task.cancel()
        await asyncio.gather(run_task, return_exceptions=True)
    assert run_task.cancelled()
    assert {task.get_name() for task in live_driver_tasks} >= {
        "soak-ws-state",
        "soak-ws-audio",
    }
    leftover = [task.get_name() for task in live_driver_tasks if not task.done()]
    assert leftover == []


@pytest.mark.timeout(10, method="thread")
@pytest.mark.parametrize("renew", [True, False], ids=["renewed", "no-renew-control"])
async def test_soak_multi_session_tx_catches_a_leak_whatever_the_age_of_the_leases(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock, renew: bool
) -> None:
    """An old leaked lease must survive the driver's check after renewal.

    Exercise the real cycle cleanup and authority without socket I/O. The
    no-renew control proves that these old leases otherwise expire before the
    check ends, hiding the leak. Other tests cover the full TX/socket path.
    """
    monkeypatch.setattr(ControllerAuthority, "TTL_MS", 8_000)
    monkeypatch.setattr(soak_driver, "time", SimpleNamespace(monotonic=virtual_clock))

    async def cleanup() -> None:
        pass

    controller = ControllerAuthority(
        ready=lambda: True, cleanup=cleanup, clock=virtual_clock
    )
    closed: list[float] = []
    renewed: list[float] = []
    opened = asyncio.Event()
    finish_steps = asyncio.Event()

    class FakeClient:
        def __init__(self, base_url: str) -> None:
            self.ticket: Any = None

        async def open(self) -> None:
            grant = controller.acquire("pro")
            self.ticket = controller.attach(grant["controller_key"], "primary", "test")

        async def renew(self) -> None:
            if renew:
                controller.heartbeat(self.ticket)
                renewed.append(virtual_clock())

        async def close(self) -> None:
            # Simulate a broken channel detach: the actual authority retains it.
            assert controller.is_session_owner(self.ticket.tx_owner)
            closed.append(virtual_clock())

    async def steps(
        self: soak_driver.SoakDriver, mode: str, clients: list[Any], problems: list[str]
    ) -> None:
        assert mode == "unkey"
        for client in clients:
            await client.open()
        opened.set()
        await finish_steps.wait()

    monkeypatch.setattr(soak_driver, "_TxSessionClient", FakeClient)
    monkeypatch.setattr(soak_driver.SoakDriver, "_tx_sessions_steps", steps)
    monkeypatch.setattr(soak_driver, "_TX_END_MODES", ("unkey",))
    driver = soak_driver.SoakDriver(
        _smoke_config(tx_sessions_interval_s=100.0),
        "http://unused",
        "unused",
        SimpleNamespace(ptt_on=False),
        session_count=lambda: len(controller._sessions),
    )
    driver._connection_state = "connected"
    run = asyncio.create_task(driver._tx_sessions_once())
    try:
        await virtual_clock.elapse(0)
        assert opened.is_set()
        # Leave 1.5 s of the original 8 s lease before cleanup begins.
        await virtual_clock.elapse(6.5)
        finish_steps.set()
        await virtual_clock.elapse(0)
        assert len(closed) == 2
        assert len(renewed) == (2 if renew else 0)
        assert not run.done()
        await virtual_clock.elapse(soak_driver._TX_SESSION_END_S + 0.2)
        assert run.done()
        run.result()
        report = driver._build_report()
        tx = report["criteria"]["txSessions"]
        if renew:
            assert tx["status"] == "FAIL", tx
            assert any("left after the cycle" in v for v in tx["violations"]), tx
            assert report["verdict"] == "FAIL"
            assert len(controller._sessions) == 2
        else:
            assert tx["status"] == "PASS", tx
            assert tx["violations"] == [], tx
            assert not controller._sessions
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        controller.revoke()
        await controller.settle()


class _TxReplySocket:
    closed = False

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[tuple[str, asyncio.Event]] = asyncio.Queue()
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.transmissions: list[dict[str, Any]] = []
        self._consumed: asyncio.Event | None = None

    def __aiter__(self) -> _TxReplySocket:
        return self

    async def __anext__(self) -> aiohttp.WSMessage:
        if self._consumed is not None:
            self._consumed.set()
        text, self._consumed = await self.incoming.get()
        return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, text, "")

    async def send_json(self, data: dict[str, Any]) -> None:
        self.transmissions.append(data)
        self.sent.put_nowait(data)

    async def send_text(self, text: str) -> None:
        consumed = asyncio.Event()
        self.incoming.put_nowait((text, consumed))
        await consumed.wait()

    async def deliver(self, data: dict[str, object]) -> None:
        await self.send_text(json.dumps(data))


async def test_tx_session_client_drains_and_dispatches_without_a_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = soak_driver._TxSessionClient("http://unused")
    ws = _TxReplySocket()
    client._ws = ws  # type: ignore[assignment]
    client._reader = asyncio.create_task(client._read(), name="soak-tx-reader")
    handler = ControlHandler(ws, SerialMockRadio(), "test", "IC-7610")  # type: ignore[arg-type]

    async def enqueue(*args: object, **kwargs: object) -> dict[str, object]:
        return {}

    monkeypatch.setattr(handler, "_enqueue_command", enqueue)

    async def cleanup() -> None:
        pass

    controller = ControllerAuthority(ready=lambda: True, cleanup=cleanup)
    grant = controller.acquire("pro")
    primary = controller.attach(grant["controller_key"], "primary", "soak-test")
    tasks: list[asyncio.Task[Any]] = []
    try:
        # No command is waiting; an event still reaches the single reader.
        await ws.deliver({"type": "state_update", "data": {}})
        first = asyncio.create_task(client.command("ptt_on"))
        tasks.append(first)
        key = await ws.sent.get()
        second = asyncio.create_task(client.command("ptt_off"))
        tasks.append(second)
        unkey = await ws.sent.get()
        await handler._dispatch_command(unkey["id"], "ptt_off", {})
        assert await second is True
        assert not first.done()
        await handler._send_command_failure(
            key["id"], "ptt_on", RuntimeError("refused")
        )
        assert await first is False

        # renew() cancels an in-flight background beat. Its late reply must
        # not acknowledge the new renewal used by the session-leak check.
        old_beat = asyncio.create_task(client._renew_once())
        tasks.append(old_beat)
        client._heartbeat = old_beat
        assert (await ws.sent.get())["type"] == "controller_heartbeat"
        renewal = asyncio.create_task(client.renew())
        tasks.append(renewal)
        assert (await ws.sent.get())["type"] == "controller_heartbeat"
        assert old_beat.cancelled()
        await ws.deliver(controller.heartbeat(primary))
        assert not renewal.done()
        await ws.deliver(controller.heartbeat(primary))
        await renewal
        assert not client._responses
        assert not client._heartbeat_replies

        pending = asyncio.create_task(client.command("ptt_on"))
        tasks.append(pending)
        await ws.sent.get()
        reader = client._reader
        assert reader is not None
        await client.stop_reader()
        assert reader.cancelled()
        assert client._reader is None
        assert await pending is False
        assert not client._responses
        await client.renew()
        assert ws.sent.empty(), "a half_open holder must not renew or restart reading"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()
        controller.revoke()
        await controller.settle()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"type": "response", "id": [], "ok": True, "result": {}},
        {"type": "response", "id": "soak-1", "ok": 1, "result": {}},
        {"type": "response", "id": "soak-1", "ok": True},
        {"type": "response", "id": "soak-1", "ok": False},
        {"type": "controller_heartbeat"},
        {"type": "controller_heartbeat", "generation": True},
    ],
)
def test_tx_reply_rejects_invalid_producer_fields(payload: object) -> None:
    with pytest.raises(ValueError):
        soak_driver._parse_tx_reply(json.dumps(payload))


async def test_periodic_heartbeat_survives_delayed_reply(
    virtual_clock: VirtualClock,
) -> None:
    async def cleanup() -> None:
        pass

    controller = ControllerAuthority(
        ready=lambda: True, cleanup=cleanup, clock=virtual_clock
    )
    grant = controller.acquire("pro")
    primary = controller.attach(grant["controller_key"], "primary", "successor")
    client = soak_driver._TxSessionClient("http://unused")
    ws = _TxReplySocket()
    client._ws = ws  # type: ignore[assignment]
    client._reader = asyncio.create_task(client._read(), name="soak-tx-reader")
    processed = 0

    async def serve() -> None:
        nonlocal processed
        while True:
            request = await ws.sent.get()
            assert request["type"] == "controller_heartbeat"
            reply = controller.heartbeat(primary)
            processed += 1
            if processed == 1:
                await asyncio.sleep(soak_driver._TX_RENEW_TIMEOUT_S + 0.5)
            await ws.deliver(reply)

    server = asyncio.create_task(serve())
    client.start_heartbeat()
    try:
        interval = ControllerAuthority.HEARTBEAT_MS / 1000
        await virtual_clock.elapse(interval + soak_driver._TX_RENEW_TIMEOUT_S + 0.1)
        assert processed == 1, "the first reply is still delayed"
        assert len(ws.transmissions) >= 2, "renewal must continue without an ACK"
        heartbeat = client._heartbeat
        assert heartbeat is not None and not heartbeat.done()
        await virtual_clock.elapse(2 * ControllerAuthority.TTL_MS / 1000)
        assert processed >= 5
        assert not heartbeat.done()
        controller.validate(primary)
        assert controller.is_session_owner(primary.tx_owner)
        await client.renew()
        assert not client._heartbeat_replies
    finally:
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)
        await client.close()
        controller.revoke()
        await controller.settle()


@pytest.mark.parametrize(
    "renew_timeout_s",
    [soak_driver._TX_RENEW_TIMEOUT_S, 0],
    ids=["default-timeout", "reply-later-than-timeout"],
)
async def test_renew_gives_a_session_its_full_lease_whatever_its_age(
    monkeypatch: pytest.MonkeyPatch,
    renew_timeout_s: float,
) -> None:
    """The leak check after a TX cycle must not depend on the leases' phase.

    The cycle renews every live lease just before it closes its clients, so a
    session that is not ended by its channel's loss stays a full ``TTL_MS``.
    Driven on a virtual clock seeded from the controller's own clock: a lease
    aged to within 1.5 s of its end is back at the full ``TTL_MS`` after
    ``renew``, deterministically. ``renew`` is best effort and returns
    silently if the reply misses ``_TX_RENEW_TIMEOUT_S``. The test therefore
    waits for the server to apply the beat instead of assuming the reply came
    inside ``_TX_RENEW_TIMEOUT_S``.
    """
    from rigplane.runtime.controller_authority import ControllerAuthority

    stack = await soak_driver._start_simulator_stack(managed_tx=True)
    try:
        controller = stack.web._controller
        clock = VirtualClock(start=controller._clock())
        controller._clock = clock
        client = soak_driver._TxSessionClient(f"http://127.0.0.1:{stack.web_port}")
        await client.open()
        try:
            (session,) = controller._sessions.values()
            clock.advance((ControllerAuthority.TTL_MS - 1500) / 1000)
            assert session.deadline - clock() == pytest.approx(1.5)
            if renew_timeout_s != soak_driver._TX_RENEW_TIMEOUT_S:
                monkeypatch.setattr(soak_driver, "_TX_RENEW_TIMEOUT_S", renew_timeout_s)
            await client.renew()
            ttl = ControllerAuthority.TTL_MS / 1000
            await await_until(
                lambda: session.deadline - clock() == pytest.approx(ttl),
                timeout=30.0,
                description="the server applying the renewed lease deadline",
            )
            assert session.deadline - clock() == pytest.approx(ttl)
            # A leaked session then outlives the check window by at least one
            # reaper tick, so the reaper cannot end it inside the window: the
            # coincidence of lease end and window end that failed the release
            # validation run (publish.yml, 3.13) cannot recur.
            margin = ttl - soak_driver._TX_SESSION_END_S
            assert margin >= ControllerAuthority.HEARTBEAT_MS / 1000
        finally:
            await client.close()
    finally:
        await stack.aclose()


async def _parked() -> None:
    """A never-completing task that arms no timer.

    Leak and boundary tasks only have to be pending in the task population
    the stability criteria count; parking them on an event (rather than a
    long ``asyncio.sleep``) keeps the suite off the real clock.
    """

    await asyncio.Event().wait()


def _process_script(
    fds_values: list[int],
    tasks_values: list[int] | None = None,
    tasks: int = 30,
) -> Callable[[], dict[str, int]]:
    """A runtime ``process`` feed replaying scripted counts, then holding."""
    fds = iter(fds_values)
    last_fds = fds_values[-1]
    task_feed = iter(tasks_values) if tasks_values is not None else None
    last_tasks = tasks_values[-1] if tasks_values is not None else tasks

    def script() -> dict[str, int]:
        return {
            "rssBytes": 1024,
            "openFds": next(fds, last_fds),
            "asyncioTasks": (
                next(task_feed, last_tasks) if task_feed is not None else tasks
            ),
        }

    return script


class _SettleClock:
    """A controlled monotonic clock for the settle's deadline math.

    Every scripted sample costs ``sample_cost_s`` of window time and
    every recorded sleep advances the clock by its delay, so the test
    decides exactly when the settle's window expires without waiting
    for real time to pass. Installed as a ``time``-module stub inside
    ``soak_driver`` only: on Python 3.13 the event loop's ``time()``
    reads ``time.monotonic`` dynamically, so patching the stdlib module
    attribute globally would freeze the loop's own timers.
    """

    def __init__(self, sample_cost_s: float) -> None:
        self.now = 1000.0
        self._sample_cost_s = sample_cost_s

    def monotonic(self) -> float:
        return self.now

    def advance_by_sample(self) -> None:
        self.now += self._sample_cost_s

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _run_cycle_with_process_script(
    monkeypatch: pytest.MonkeyPatch,
    script: Callable[[], dict[str, int]],
    *,
    hang_call: int | None = None,
    hang_event: asyncio.Event | None = None,
    probe_diagnostics: bool = False,
    task_provenance: bool = False,
    clock: _SettleClock | None = None,
    baseline_settle: bool = False,
    owned_counts: bool = False,
    audio_rebuilding: Callable[[], bool] = lambda: False,
    reconnected: Callable[[], None] = lambda: None,
) -> tuple[soak_driver.SoakDriver, list[float]]:
    """One recovered cycle over a scripted feed; records asyncio.sleep delays.

    The pre-reconnect baseline settle (MOR-4373) is OFF by default: the
    post-settle tests below script the pre probe as three flat samples and
    pin the post settle's own samples and sleeps. The baseline settle has its
    own tests (``baseline_settle=True``), which also show the old failure
    mode with it off.

    ``hang_call`` makes the Nth ``fetch_runtime`` call sleep 30 real
    seconds (an unbounded sampler hang). ``hang_event``, when given,
    parks that call on an event instead — set when the hang starts, and
    never released: the caller drives the settle's virtual clock past
    the window itself, so the in-task timeout on the remaining window
    is what ends the sample, deterministically. ``clock``, when given,
    is only advanced by every sample and sleep recorded here, driving
    the settle's deadline arithmetic; installing it as the driver's
    ``time.monotonic`` is the caller's job (see the window and clamp
    tests), because patching the ``time`` module attribute inside the
    helper would scope the stub to every caller whether wanted or not.
    """
    driver = soak_driver.SoakDriver(
        soak_driver.SoakConfig(
            duration_s=45,
            probe_diagnostics=probe_diagnostics,
            task_provenance=task_provenance,
        ),
        "http://127.0.0.1:1",
        "127.0.0.1:1",
        SimpleNamespace(fault_plan=None),
    )
    sampler = soak_driver.ProcessMetricsSampler(object(), "http://127.0.0.1:1")
    real_sleep = asyncio.sleep
    sleeps: list[float] = []
    calls = 0

    async def runtime() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if hang_call is not None and calls == hang_call:
            if hang_event is not None:
                hang_event.set()
                await asyncio.Event().wait()
            else:
                await real_sleep(30.0)
        feed = script()
        if clock is not None:
            clock.advance_by_sample()
        return {"process": feed}

    async def status() -> str:
        return "connected"

    async def control(action: str) -> None:
        pass

    async def wait(*args: Any, **kwargs: Any) -> bool:
        return True

    async def connect(deadline: float) -> bool:
        reconnected()
        return True

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        if clock is not None:
            clock.advance(delay)

    real_probe = driver._stability_probe

    async def probe(
        phase: str = "pre",
        *,
        settle_baseline: bool = False,
        pre: soak_driver.ProcessSample | None = None,
    ) -> Any:
        return await real_probe(
            phase, settle_baseline=settle_baseline and baseline_settle, pre=pre
        )

    async def drain() -> None:
        pass

    if owned_counts:
        driver._runtime_task_adapter = SimpleNamespace(
            wait_for_transient_work=drain, audio_rebuilding=audio_rebuilding
        )
    monkeypatch.setattr(driver, "_stability_probe", probe)
    monkeypatch.setattr(sampler, "fetch_runtime", runtime)
    monkeypatch.setattr(sampler, "fetch_connection_status", status)
    monkeypatch.setattr(driver, "_post_radio_control", control)
    monkeypatch.setattr(driver, "_wait_connection", wait)
    monkeypatch.setattr(driver, "_do_connect_until_recovered", connect)
    monkeypatch.setattr(soak_driver.asyncio, "sleep", sleep)
    monkeypatch.setattr(driver, "_elapsed", lambda: 10.0)
    driver._sampler = sampler
    await driver._reconnect_cycle()
    return driver, sleeps


def _stability_status(entry: dict[str, Any], field: str) -> dict[str, Any]:
    return soak_driver._stability_criterion(
        soak_driver._stability_checks([entry], field)
    )


async def test_stability_post_probe_settles_a_transient_fd_surplus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draining transient must not read as a leak (MOR-3575, CI 39451768550)."""
    script = _process_script(
        [48, 48, 48, 56, 55, 54, 53, 52, 51, 50, 49, 48, 48, 48, 48, 48, 48]
    )
    driver, sleeps = await _run_cycle_with_process_script(monkeypatch, script)
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 48
    assert entry["tasksPost"] == 30
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert _stability_status(entry, "tasks")["status"] == "PASS"
    assert sleeps[0] == 3.0
    settle = sleeps[1:]
    assert settle and all(s == soak_driver._STABILITY_SETTLE_STEP_S for s in settle)
    assert sum(settle) < soak_driver._STABILITY_SETTLE_WINDOW_S


async def test_stability_post_probe_still_fails_a_persistent_fd_surplus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A surplus that never drains still fails (MOR-3575 control)."""
    script = _process_script([48, 48, 48] + [55] * 30)
    driver, sleeps = await _run_cycle_with_process_script(monkeypatch, script)
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 55
    assert _stability_status(entry, "fds")["status"] == "FAIL"
    # The flat surplus never clears: the settle runs its full resample
    # budget (window / step) before the re-probe still fails.
    budget = int(
        soak_driver._STABILITY_SETTLE_WINDOW_S // soak_driver._STABILITY_SETTLE_STEP_S
    )
    assert sleeps == [3.0] + [soak_driver._STABILITY_SETTLE_STEP_S] * budget


async def test_stability_settle_waits_out_a_plateau_before_further_decay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flat pair mid-drain is not the settled value (MOR-3575)."""
    script = _process_script(
        [48, 48, 48, 56, 55, 54, 55, 55, 55, 54, 53, 52, 51, 50, 49, 48, 48, 48, 48, 48]
    )
    driver, sleeps = await _run_cycle_with_process_script(monkeypatch, script)
    (entry,) = driver._reconnects
    assert entry["fdsPost"] == 48
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert len(sleeps) > 2


async def test_stability_settle_is_bounded_by_its_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window, not the resample budget, ends a never-settling feed.

    A controlled monotonic clock drives the deadline arithmetic: with a
    1.0 s window, every sample costs 0.1 s of it and every sleep
    advances the clock by its delay. After the first settle sample and
    one 0.25 s step the next settle sample starts with 0.65 s of window
    left — and that late sample hangs for 30 real seconds, so the
    in-task timeout on the remaining window gives up on it. The settle
    ends after a single step although the budget allows four, and the
    cycle still concludes with a FAIL on the never-settling counts.
    Remove the sample-bounding timeout and this goes red: the 30 s hang
    outruns the outer bound instead of being cancelled at the window's
    end. (The step-sleep clamp is pinned separately, by
    test_stability_settle_clamps_its_step_sleep_to_the_remaining_window.)
    """
    real_monotonic = time.monotonic
    monkeypatch.setattr(soak_driver, "_STABILITY_SETTLE_WINDOW_S", 1.0)
    clock = _SettleClock(sample_cost_s=0.1)
    monkeypatch.setattr(soak_driver, "time", SimpleNamespace(monotonic=clock.monotonic))
    falling = itertools.chain([48, 48, 48], itertools.count(10**9, -1))

    def script() -> dict[str, int]:
        return {"rssBytes": 1024, "openFds": next(falling), "asyncioTasks": 30}

    started = real_monotonic()
    driver, sleeps = await asyncio.wait_for(
        _run_cycle_with_process_script(monkeypatch, script, hang_call=8, clock=clock),
        timeout=10.0,
    )
    assert real_monotonic() - started < 5.0
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert _stability_status(entry, "fds")["status"] == "FAIL"
    # One clamped step sleep; the late hung sample consumed the rest of
    # the window, so the settle ended by the window — not by its budget
    # of four steps (window 1.0 s / step 0.25 s) nor by a calm reading
    # (the counts fall forever, so calm never reaches its threshold).
    assert sleeps == [3.0, soak_driver._STABILITY_SETTLE_STEP_S]


async def test_stability_settle_clamps_its_step_sleep_to_the_remaining_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step sleep never outruns the window (MOR-3575).

    A controlled clock with 0.8 s samples leaves 0.2 s of the 1.0 s
    window after the settle's first sample, so the step sleep is
    clamped to that 0.2 s instead of its full 0.25 s; the next
    resample then starts past the window and the settle ends. Remove
    the clamp and this goes red: the recorded sleep is the full 0.25 s
    step.
    """
    monkeypatch.setattr(soak_driver, "_STABILITY_SETTLE_WINDOW_S", 1.0)
    clock = _SettleClock(sample_cost_s=0.8)
    monkeypatch.setattr(soak_driver, "time", SimpleNamespace(monotonic=clock.monotonic))
    falling = itertools.chain([48, 48, 48], itertools.count(10**9, -1))

    def script() -> dict[str, int]:
        return {"rssBytes": 1024, "openFds": next(falling), "asyncioTasks": 30}

    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, clock=clock
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert _stability_status(entry, "fds")["status"] == "FAIL"
    assert sleeps[0] == 3.0
    # Clamped to the 0.2 s left of the window — not the full 0.25 s step
    # (the controlled clock's deadline arithmetic carries float error,
    # so compare approximately and against the step bound).
    assert sleeps[1] == pytest.approx(1.0 - 0.8)
    assert sleeps[1] < soak_driver._STABILITY_SETTLE_STEP_S


@virtual_clock  # type: ignore[untyped-decorator]
async def test_stability_settle_gives_up_on_a_hung_sample(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sample past the window ends the settle; the cycle still concludes.

    The 7th runtime call is the settle's first sample; it parks on an
    event (an unbounded sampler hang with no timer of any kind) against
    a virtual 50 ms window. The test advances the shared virtual clock
    past the window, which fires the in-task timeout on the remaining
    window and ends the sample: without the timeout in _settle_sample
    the parked sample never ends and the virtual-clock watchdog trips
    instead of this test passing. Nothing here waits out real time.
    """
    clock.scope_to(monkeypatch, soak_driver)
    monkeypatch.setattr(soak_driver, "_STABILITY_SETTLE_WINDOW_S", 0.05)
    script = _process_script([48, 48, 48, 56, 55, 54, 48, 48, 48])
    hung = asyncio.Event()
    cycle = asyncio.create_task(
        _run_cycle_with_process_script(
            monkeypatch,
            script,
            hang_call=2 * soak_driver._STABILITY_PROBE_COUNT + 1,
            hang_event=hung,
        )
    )
    await await_until(hung.is_set, description="the hung settle sample starting")
    await clock.elapse(soak_driver._STABILITY_SETTLE_WINDOW_S + 0.01)
    driver, sleeps = await cycle
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 48
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert sleeps == [3.0]


@virtual_clock  # type: ignore[untyped-decorator]
async def test_stability_settle_counts_no_task_of_its_own(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settle's bound must not add a task to the counts it takes.

    Five long-lived tasks make a task delta that sits exactly at
    tolerance, and the sampler counts the live loop both ways the
    report does — ``len(asyncio.all_tasks())`` (the runtime route,
    server.py) and the non-``soak-`` fallback. CI's quick suite runs
    Python 3.11 (``UV_PYTHON: "3.11"`` in quick.yml), whose
    ``wait_for`` runs the awaited coroutine as a task of its own;
    Python 3.12+ reimplemented ``wait_for`` over ``asyncio.timeout``,
    in-task, so this host's 3.13 cannot show the bias unaided and the
    monkeypatched ``wait_for`` restores the 3.11 wrap. Under that
    wrap a ``wait_for``-bounded settle measures one task above the
    delta, the boundary reads as a surplus that never drains, and the
    settle spins to its window; the in-task bound never calls
    ``wait_for``, both routes read exactly the delta, and the settle
    reaches validation after the initial sample plus three stable readings,
    and the validating trio sees the same task population.
    """
    driver = soak_driver.SoakDriver(
        soak_driver.SoakConfig(duration_s=45),
        "http://127.0.0.1:1",
        "127.0.0.1:1",
        SimpleNamespace(fault_plan=None),
    )
    runtime_route_counts: list[int] = []
    fallback_route_counts: list[int] = []

    class _LiveTaskCountingSampler:
        async def sample(
            self,
            t_s: float,
            capture: Any = None,
            *,
            task_probe: Any = None,
        ) -> soak_driver.ProcessSample:
            runtime_route_counts.append(len(asyncio.all_tasks()))
            fallback_route_counts.append(soak_driver._server_asyncio_task_count())
            return soak_driver.ProcessSample(
                t_s=t_s,
                rss_bytes=1024,
                fds=48,
                asyncio_tasks=fallback_route_counts[-1],
                connection="connected",
            )

    driver._sampler = _LiveTaskCountingSampler()
    real_wait_for = asyncio.wait_for

    async def wait_for_wrapping_its_awaitable_in_a_task(
        awaiting: Any, timeout: float
    ) -> Any:
        return await real_wait_for(asyncio.ensure_future(awaiting), timeout)

    # The settle's window, deadlines and step sleeps all run on the shared
    # virtual clock: each step sleep jumps it by exactly 0.25 s, so the four
    # readings and the at-tolerance verdict are exact with no real waiting.
    # No virtual timer has to fire for the settle to conclude (it ends on
    # the calm streak, inside the window), so nothing is advanced explicitly
    # — elapsing past the window would end the settle before the streak the
    # assertions below pin.
    clock.scope_to(monkeypatch, soak_driver)
    monkeypatch.setattr(
        soak_driver.asyncio, "wait_for", wait_for_wrapping_its_awaitable_in_a_task
    )
    baseline_runtime = len(asyncio.all_tasks())
    baseline_fallback = soak_driver._server_asyncio_task_count()
    extras = [
        asyncio.create_task(_parked()) for _ in range(soak_driver.STABILITY_TOLERANCE)
    ]
    try:
        pre = soak_driver.ProcessSample(
            t_s=0.0,
            rss_bytes=1024,
            fds=48,
            asyncio_tasks=baseline_fallback,
            connection="connected",
        )
        await driver._stability_probe("post", pre=pre)
    finally:
        for extra in extras:
            extra.cancel()
        await asyncio.gather(*extras, return_exceptions=True)
    assert fallback_route_counts
    assert all(
        count - baseline_fallback == soak_driver.STABILITY_TOLERANCE
        for count in fallback_route_counts
    )
    assert all(
        count - baseline_runtime == soak_driver.STABILITY_TOLERANCE
        for count in runtime_route_counts
    )
    expected_samples = (
        1
        + soak_driver._STABILITY_SETTLE_STABLE_READINGS
        + soak_driver._STABILITY_PROBE_COUNT
    )
    assert len(fallback_route_counts) == expected_samples


async def test_stability_settle_waits_out_a_long_plateau_before_late_decay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plateau above tolerance is not settled until it decays (MOR-3575)."""
    script = _process_script(
        [48, 48, 48, 56, 55, 54]
        + [55] * 8
        + [54, 53, 52, 51, 50, 49, 48, 48, 48, 48, 48, 48, 48]
    )
    driver, sleeps = await _run_cycle_with_process_script(monkeypatch, script)
    (entry,) = driver._reconnects
    assert entry["fdsPost"] == 48
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert len(sleeps[1:]) > 3


async def test_stability_settle_applies_under_probe_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capture must not disable the settle: same transient, same PASS (MOR-3575).

    The transient trio is dropped so the settled re-probe fits the
    six-probe bound; the report keeps the settled post trio.
    """
    script = _process_script(
        [48, 48, 48, 56, 55, 54, 53, 52, 51, 50, 49, 48, 48, 48, 48, 48, 48]
    )
    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, probe_diagnostics=True
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 48
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert len(sleeps) > 1
    diagnostic = driver._build_report()["probeDiagnostics"]
    assert diagnostic["maxProbes"] == 6
    assert [p["phase"] for p in diagnostic["probes"]] == ["pre"] * 3 + ["post"] * 3
    assert [p["sequence"] for p in diagnostic["probes"]] == list(range(1, 7))
    assert diagnostic["phases"]["post"]["median"]["fds"] == 48
    assert diagnostic["phases"]["post"]["status"] == "complete"


async def test_stability_settle_applies_under_task_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task capture must not disable the settle either (MOR-3575).

    Nine probes begin (the transient post trio plus its settled
    re-probe) but the transient trio is dropped first, so at most six
    are ever retained.
    """
    script = _process_script(
        [48, 48, 48, 56, 55, 54, 53, 52, 51, 50, 49, 48, 48, 48, 48, 48, 48]
    )
    calls: list[str] = []
    retained_high_water = 0
    original = soak_driver._TaskProvenance.begin_probe

    def counting(self: Any, phase: str) -> dict[str, Any]:
        nonlocal retained_high_water
        calls.append(phase)
        probe = original(self, phase)
        assert self.active is not None
        retained_high_water = max(retained_high_water, len(self.active["probes"]))
        return probe

    monkeypatch.setattr(soak_driver._TaskProvenance, "begin_probe", counting)
    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, task_provenance=True
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 48
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert len(sleeps) > 1
    assert calls == ["pre"] * 3 + ["post"] * 6
    assert retained_high_water == 6


async def test_stability_post_probe_settles_a_transient_tasks_surplus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settle covers task counts too: FDs stable, tasks drain (MOR-3575)."""
    script = _process_script(
        [48] * 18,
        tasks_values=[30] * 3 + [38, 37, 36, 35, 34, 33, 32, 31] + [30] * 7,
    )
    driver, sleeps = await _run_cycle_with_process_script(monkeypatch, script)
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 48
    assert entry["tasksPost"] == 30
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert _stability_status(entry, "tasks")["status"] == "PASS"
    # Eight resamples: every task decrease resets the calm count.
    assert len(sleeps[1:]) == 8


async def test_stability_post_probe_still_fails_a_persistent_tasks_surplus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task surplus that never drains still fails; FDs stay green (MOR-3575)."""
    script = _process_script([48] * 30, tasks_values=[30, 30, 30] + [37] * 27)
    driver, sleeps = await _run_cycle_with_process_script(monkeypatch, script)
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["fdsPost"] == 48
    assert entry["tasksPost"] == 37
    assert _stability_status(entry, "fds")["status"] == "PASS"
    assert _stability_status(entry, "tasks")["status"] == "FAIL"
    budget = int(
        soak_driver._STABILITY_SETTLE_WINDOW_S // soak_driver._STABILITY_SETTLE_STEP_S
    )
    assert sleeps == [3.0] + [soak_driver._STABILITY_SETTLE_STEP_S] * budget


# ---------------------------------------------------------------------------
# MOR-4373: the pre-reconnect baseline is settled like the post sample. Transient
# server tasks (a debounced state broadcast, a CI-V command still in flight)
# outlive the paused periodic actions that created them: probing at once reads
# them into the baseline, and the settled post count then sits BELOW it. CI run
# 42898960365 (shard 4 of Core quick, host load from seven concurrent jobs):
# tasks pre 37, post 34, in-process tolerance 2. These scripted cycles run
# without the in-process adapter, so they use the process-wide tolerance (5):
# the feed drains from 40.
# ---------------------------------------------------------------------------


_DRAINING_BASELINE_TASKS = [40, 40, 34, 34, 34, 34] + [34] * 3 + [34] * 3 + [34] * 12


async def test_stability_baseline_settles_tasks_still_draining_at_pre(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A baseline still draining at pre is settled before it is recorded."""
    script = _process_script([48] * 30, tasks_values=_DRAINING_BASELINE_TASKS)
    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=True
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["tasksPre"] == 34
    assert entry["tasksPost"] == 34
    assert _stability_status(entry, "tasks")["status"] == "PASS"
    assert _stability_status(entry, "fds")["status"] == "PASS"
    # Baseline settle: four resamples (the drop resets the calm count), then
    # the post settle's 3 s wait.
    assert sleeps[:5] == [soak_driver._STABILITY_SETTLE_STEP_S] * 5
    assert 3.0 in sleeps


async def test_stability_without_baseline_settle_fails_a_drained_deficit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control: the same feed without the baseline settle is the CI failure.

    The pre probe reads 40 (still draining), the settled post reads 34: a
    delta of -6 against the process-wide tolerance 5 of these scripted cycles. This is the behaviour the baseline
    settle removes; it stays here so the failure mode is documented and the
    settle test above cannot pass by accident.
    """
    script = _process_script([48] * 30, tasks_values=_DRAINING_BASELINE_TASKS)
    driver, _sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=False
    )
    (entry,) = driver._reconnects
    assert entry["tasksPre"] == 40
    assert entry["tasksPost"] == 34
    assert _stability_status(entry, "tasks")["status"] == "FAIL"


@pytest.mark.parametrize("dip_at", ["calm-streak", "pre-trio", "post-trio"])
@pytest.mark.parametrize("leaked", [0, 1], ids=["clean", "one-socket-left-open"])
async def test_stability_counts_are_not_taken_while_audio_rebuilds(
    monkeypatch: pytest.MonkeyPatch, dip_at: str, leaked: int
) -> None:
    """One socket is closed while the audio path is rebuilt (MOR-6071).

    A count taken then must not become the pre or the post value: it fails a
    clean run, and after the reconnect it hides a socket left open.
    """
    # (fds, rebuilding) as read, before and after the forced reconnect.
    low = (11 + (leaked if dip_at == "post-trio" else 0), True)
    before = {
        "calm-streak": [(11, True)] * 6,
        "pre-trio": [(12, False)] * 4 + [(11, True)] * 3,
        "post-trio": [],
    }[dip_at]
    after = [low] * 3 if dip_at == "post-trio" else []
    feed, healthy = iter(before), 12
    rebuilding = False

    def counts() -> dict[str, int]:
        nonlocal rebuilding
        fds, rebuilding = next(feed, (healthy, False))
        return {"rssBytes": 1024, "openFds": fds, "asyncioTasks": 30}

    def reconnected() -> None:
        nonlocal feed, healthy
        feed, healthy = iter(after), 12 + leaked

    driver, _sleeps = await _run_cycle_with_process_script(
        monkeypatch,
        counts,
        baseline_settle=True,
        owned_counts=True,
        audio_rebuilding=lambda: rebuilding,
        reconnected=reconnected,
    )
    (entry,) = driver._reconnects
    assert entry["fdsPre"] == 12
    assert entry["fdsPost"] == 12 + leaked
    assert _stability_status(entry, "fds")["status"] == ("FAIL" if leaked else "PASS")


async def test_adapter_reports_the_radios_audio_rebuild() -> None:
    """The two signals are read off a real radio, not off a stand-in."""
    radio = IcomRadio("127.0.0.1", model="IC-7610")
    adapter = soak_driver._RuntimeTaskAdapter(
        SimpleNamespace(web=SimpleNamespace(), radio=radio), None
    )
    assert not adapter.audio_rebuilding()
    session = radio.audio_session
    assert not adapter.audio_rebuilding()

    repair = session._rx_repair._start_audio_silence_repair()
    assert adapter.audio_rebuilding()
    await repair
    assert not adapter.audio_rebuilding()

    session._state = AudioSessionState.RECOVERING
    assert adapter.audio_rebuilding()


async def test_stability_pre_probe_is_not_lifted_by_the_stacks_own_poll_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre probe reads the resident population, not a poll in flight (MOR-5212).

    The baseline settle ends on a calm streak, and the three probe samples
    follow within milliseconds. The stack's own periodic work is not paused
    by the driver: the radio poller's CI-V command in flight, its Python
    3.11 ``wait_for`` inner task and a second debounced state broadcast
    were alive in two of the three pre samples of CI run
    ``test_soak_multi_session_tx_passes_in_every_end_mode_beside_a_reconnect``
    (tasksPre 38, tasksPost 35, delta -3 against the owned tolerance 2).
    The same feed with the in-process tolerances: the settle saw the
    resident 35, so the baseline is 35 however the last three samples read.
    RED on the old probe: it reported the median of its own three samples.
    """
    # settle: 38, 35 (a decrease resets the calm streak), 35, 35, 35;
    # pre probe: 38, 38, 38; post probe: 35, 35, 35.
    tasks_values = [38, 35, 35, 35, 35] + [38] * 3 + [35] * 3
    script = _process_script([48] * 20, tasks_values=tasks_values)

    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=True, owned_counts=True
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["ownedPopulation"] is True
    assert entry["tasksPre"] == 35
    assert entry["tasksPost"] == 35
    assert _stability_status(entry, "tasks")["status"] == "PASS"
    assert _stability_status(entry, "fds")["status"] == "PASS"
    # Baseline settle: four resamples (the drop resets the calm count), then
    # the post settle's 3 s wait.
    assert sleeps[:4] == [soak_driver._STABILITY_SETTLE_STEP_S] * 4
    assert sleeps[4] == 3.0


async def test_stability_post_probe_is_not_lifted_by_the_stacks_own_poll_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post validation trio can catch the same poll work as pre (MOR-5212)."""
    # Pre settle and trio, initial post trio, then post settle and trio.
    # Once the last burst drains, the feed holds at the resident count.
    tasks_values = [35] * 4 + [38] * 6 + [35] * 4 + [38] * 3 + [35] * 4
    script = _process_script([48] * len(tasks_values), tasks_values=tasks_values)
    driver, _sleeps = await _run_cycle_with_process_script(
        monkeypatch,
        script,
        baseline_settle=True,
        owned_counts=True,
        probe_diagnostics=True,
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["tasksPre"] == entry["tasksPost"] == 35
    assert _stability_status(entry, "tasks")["status"] == "PASS"
    diagnostic = driver._build_report()["probeDiagnostics"]
    assert diagnostic["phases"]["post"]["median"]["asyncioTasks"] == 38


async def test_stability_post_settle_outlasts_a_poll_command_that_stays_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pre: four settle samples and a trio; post: an initial trio, 30 lifted
    # settle samples, then four clean settle samples and a validating trio.
    tasks_values = [32] * 7 + [35, 38, 35] + [38, 35] * 15 + [32] * 7
    script = _process_script([48] * len(tasks_values), tasks_values=tasks_values)
    # The old 5 s window exhausts its 20 steps while the poll is in flight:
    # its final trio has a lifted median of 35, so tasksStability FAILs.
    driver, _sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=True, owned_counts=True
    )
    (entry,) = driver._reconnects
    assert entry["tasksPre"] == 32
    assert entry["tasksPost"] == 32
    assert _stability_status(entry, "tasks")["status"] == "PASS"


async def test_stability_post_settle_still_fails_a_poll_surplus_that_never_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    budget = int(
        soak_driver._STABILITY_SETTLE_WINDOW_S // soak_driver._STABILITY_SETTLE_STEP_S
    )
    # Seven pre samples; post: initial trio, budget + 1 settle samples,
    # then the final trio. The feed holds at 38 after its last sample.
    tasks_values = [32] * 7 + [38] * (3 + budget + 1 + 3)
    script = _process_script([48] * len(tasks_values), tasks_values=tasks_values)
    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=True, owned_counts=True
    )
    (entry,) = driver._reconnects
    assert entry["tasksPre"] == 32
    assert entry["tasksPost"] == 38
    assert _stability_status(entry, "tasks")["status"] == "FAIL"
    assert sleeps == (
        [soak_driver._STABILITY_SETTLE_STEP_S] * 3
        + [3.0]
        + [soak_driver._STABILITY_SETTLE_STEP_S] * budget
    )


async def test_stability_baseline_settle_is_bounded_by_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A baseline that never settles ends at its resample budget; the cycle goes on."""
    falling = itertools.count(1000, -1)

    def script() -> dict[str, int]:
        return {"rssBytes": 1024, "openFds": 48, "asyncioTasks": next(falling)}

    driver, sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=True
    )
    (entry,) = driver._reconnects
    assert entry["recovered"] is True
    assert entry["tasksPost"] is not None
    # The counts fall forever, so calm never reaches its threshold: the
    # baseline settle runs its full budget (window / step), then the cycle
    # proceeds to the post settle's 3 s wait.
    budget = int(
        soak_driver._STABILITY_SETTLE_WINDOW_S // soak_driver._STABILITY_SETTLE_STEP_S
    )
    assert sleeps[:budget] == [soak_driver._STABILITY_SETTLE_STEP_S] * budget
    assert sleeps[budget] == 3.0


@pytest.mark.parametrize(
    ("pre_tasks", "post_tasks", "owned_counts"),
    [(30, 40, False), (38, 41, True)],
    ids=["process-wide", "owned"],
)
async def test_stability_baseline_settle_never_hides_a_persistent_surplus(
    monkeypatch: pytest.MonkeyPatch,
    pre_tasks: int,
    post_tasks: int,
    owned_counts: bool,
) -> None:
    """A settled baseline still fails a post count that stays above it."""
    script = _process_script(
        [48] * 40, tasks_values=[pre_tasks] * 7 + [post_tasks] * 30
    )
    driver, _sleeps = await _run_cycle_with_process_script(
        monkeypatch, script, baseline_settle=True, owned_counts=owned_counts
    )
    (entry,) = driver._reconnects
    assert entry["tasksPre"] == pre_tasks
    assert entry["tasksPost"] == post_tasks
    assert _stability_status(entry, "tasks")["status"] == "FAIL"


@pytest.mark.parametrize("late_leak", [False, True], ids=["transient", "late-leak"])
async def test_stability_probe_drains_session_work_and_counts_late_leaks(
    monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock, late_leak: bool
) -> None:
    """A closing channel owns a handler, keepalive and event sender."""

    async def cleanup() -> None:
        pass

    monkeypatch.setattr(soak_driver, "time", SimpleNamespace(monotonic=virtual_clock))
    web = SimpleNamespace(
        _client_tasks={},
        _controller=ControllerAuthority(ready=lambda: True, cleanup=cleanup),
        _bg_tasks=set(),
    )
    adapter = soak_driver._RuntimeTaskAdapter(SimpleNamespace(web=web), None)
    driver = soak_driver.SoakDriver(
        _smoke_config(), "http://127.0.0.1:1", "127.0.0.1:1", SimpleNamespace()
    )
    driver._runtime_task_adapter = adapter
    sampler = soak_driver.ProcessMetricsSampler(object(), driver._base_url)
    driver._sampler = sampler
    release_channel = asyncio.Event()
    release_spike = asyncio.Event()
    release_leak = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []
    spike: list[asyncio.Task[Any]] = []

    async def channel() -> None:
        await asyncio.gather(release_channel.wait(), release_channel.wait())

    async def runtime() -> dict[str, Any]:
        return {
            "process": {
                "openFds": 20,
                "asyncioTasks": 35 + len(adapter.owned_task_population()),
                "rssBytes": 1024,
            }
        }

    async def connect(deadline: float) -> bool:
        if late_leak:
            # An initial surplus requests the existing post-settle window.
            spike.extend(asyncio.create_task(release_spike.wait()) for _ in range(3))
            tasks.extend(spike)
        return True

    settle = driver._settle_quiesced_counts
    probe_samples = driver._stability_probe_samples

    async def settle_before_leak(
        phase: str, pre: soak_driver.ProcessSample | None
    ) -> soak_driver.ProcessSample:
        if pre is not None:
            release_spike.set()
            await asyncio.gather(*spike)
        return await settle(phase, pre)

    async def probe_with_leak(
        phase: str, *, retry: bool = False
    ) -> soak_driver.ProcessSample:
        if retry:
            # The leak arrives after the calm streak, at the validating trio.
            assert len(adapter.owned_task_population()) == 0
            tasks.extend(asyncio.create_task(release_leak.wait()) for _ in range(3))
        return await probe_samples(phase, retry=retry)

    async def control(action: str) -> None:
        pass

    async def status() -> str:
        return "connected"

    async def disconnected(*args: Any, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(sampler, "fetch_runtime", runtime)
    monkeypatch.setattr(sampler, "fetch_connection_status", status)
    monkeypatch.setattr(driver, "_post_radio_control", control)
    monkeypatch.setattr(driver, "_wait_connection", disconnected)
    monkeypatch.setattr(driver, "_do_connect_until_recovered", connect)
    if late_leak:
        monkeypatch.setattr(driver, "_settle_quiesced_counts", settle_before_leak)
        monkeypatch.setattr(driver, "_stability_probe_samples", probe_with_leak)
    else:
        closing = asyncio.create_task(channel())
        web._client_tasks[closing] = "controller-session-test"
        closing.add_done_callback(web._client_tasks.pop)
        tasks.append(closing)

    cycle = asyncio.create_task(driver._reconnect_cycle(), name="soak-test-cycle")
    try:
        # The old baseline's calm streak and all three pre readings finish
        # at 0.75 s while the channel's three tasks are still pending.
        await virtual_clock.elapse(1.0)
        release_channel.set()
        # The late leak never clears, so the post settle runs its whole window.
        await virtual_clock.elapse(soak_driver._STABILITY_SETTLE_WINDOW_S + 5.0)
        assert cycle.done()
        await cycle
        (entry,) = driver._reconnects
        criterion = _stability_status(entry, "tasks")
        (check,) = criterion["checks"]
        assert (check["pre"], check["post"], check["delta"]) == (
            35,
            38 if late_leak else 35,
            3 if late_leak else 0,
        )
        assert criterion["status"] == ("FAIL" if late_leak else "PASS")
    finally:
        for task in (cycle, *tasks):
            task.cancel()
        await asyncio.gather(cycle, *tasks, return_exceptions=True)


async def test_stability_probe_waits_for_managed_websocket_socket_teardown(
    virtual_clock: VirtualClock,
) -> None:
    web = WebServer()
    key = web._controller.acquire("pro")["controller_key"]
    tx_owner = web._controller.credential(key).tx_owner
    assert tx_owner is not None
    reader = asyncio.StreamReader()
    reader.feed_data(
        (
            "GET /api/v1/ws?controller_role=primary HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            f"Sec-WebSocket-Protocol: rigplane-controller-v1.{key}\r\n\r\n"
        ).encode()
    )
    teardown_started = asyncio.Event()
    release_socket = asyncio.Event()

    async def wait_closed() -> None:
        teardown_started.set()
        await release_socket.wait()

    writer = Mock(spec=asyncio.StreamWriter)
    writer.get_extra_info.side_effect = lambda _name, default=None: default
    writer.wait_closed.side_effect = wait_closed
    driver = soak_driver.SoakDriver(
        _smoke_config(), "http://127.0.0.1:1", "127.0.0.1:1", SimpleNamespace()
    )
    driver._runtime_task_adapter = soak_driver._RuntimeTaskAdapter(
        SimpleNamespace(web=web), None
    )
    readings: list[float] = []

    async def sample(elapsed: float) -> soak_driver.ProcessSample:
        readings.append(elapsed)
        assert managed.done()
        assert managed not in web._client_tasks
        assert not ordinary.done()
        return soak_driver.ProcessSample(elapsed, 1024, 20, 35, "connected")

    driver._sampler = SimpleNamespace(sample=sample)
    web._accept_client(asyncio.StreamReader(), Mock(spec=asyncio.StreamWriter))
    (ordinary,) = web._client_tasks
    web._accept_client(reader, writer)
    (managed,) = web._client_tasks - {ordinary}
    probe = None
    try:
        await virtual_clock.elapse(0)
        assert writer.write.call_args_list[0].args[0].startswith(b"HTTP/1.1 101 ")
        reader.feed_eof()
        await virtual_clock.elapse(0)
        assert teardown_started.is_set()
        assert not managed.done()
        assert web._client_tasks[managed] == tx_owner
        assert web._client_tasks[ordinary] is None

        probe = asyncio.create_task(driver._stability_probe())
        await virtual_clock.elapse(1.0)
        assert not probe.done()
        assert not readings
        release_socket.set()
        await virtual_clock.elapse(0)
        assert probe.done()
        assert (await probe).asyncio_tasks == 35
        assert len(readings) == 3
    finally:
        release_socket.set()
        tasks = (ordinary, managed) if probe is None else (ordinary, managed, probe)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        web._controller.revoke()
        await web._controller.settle()


# ---------------------------------------------------------------------------
# MOR-3575 step 3: the in-process provider counts the owned population —
# the pending tasks created after the run's baseline, and sockets on the
# harness-created ports
# ---------------------------------------------------------------------------


def _stability_criteria_for(
    fds_pre: int, fds_post: int, tasks_pre: int, tasks_post: int
) -> dict[str, Any]:
    """The report's own criterion math on one in-process cycle: the
    entry carries ``ownedPopulation``, so fds compare exactly and tasks
    within the rebuild bound, with the constants as committed."""
    entry = _one_reconnect(300.0, 320.0)
    entry.update(
        ownedPopulation=True,
        fdsPre=fds_pre,
        fdsPost=fds_post,
        tasksPre=tasks_pre,
        tasksPost=tasks_post,
    )
    return soak_driver.evaluate_report(
        _smoke_config(duration_s=3600.0),
        _hour_of_samples(slope_bytes_per_s=1000.0),
        [entry],
    )


def _listener(backlog: int = 1) -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(backlog)
    return sock


@pytest.mark.parametrize("descriptor_kind", ["regular", "pipe-read", "pipe-write"])
def test_owned_socket_fd_count_never_duplicates_non_sockets(
    descriptor_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_fd, write_fd = os.pipe()
    try:
        with (tmp_path / "regular-file").open("wb") as regular:
            descriptors = {
                "regular": regular.fileno(),
                "pipe-read": read_fd,
                "pipe-write": write_fd,
            }

            def refuse_dup(fd: int) -> int:
                raise AssertionError(f"duplicated non-socket descriptor {fd}")

            monkeypatch.setattr(
                soak_driver,
                "os",
                SimpleNamespace(
                    listdir=lambda _: [str(descriptors[descriptor_kind])],
                    fstat=os.fstat,
                    dup=refuse_dup,
                    close=os.close,
                ),
            )
            assert soak_driver._owned_socket_fd_count(frozenset()) == 0
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_owned_socket_fd_count_sees_only_run_owned_ports() -> None:
    """Unrelated listener sockets and a pipe are invisible (no regular
    file is covered by this test); owned sockets count while open, by
    exactly one each, and stop counting once closed."""
    unrelated = _listener()
    read_fd, write_fd = os.pipe()
    owned = _listener()
    ports = frozenset({owned.getsockname()[1]})
    client = accepted = None
    try:
        assert soak_driver._owned_socket_fd_count(frozenset()) == 0
        assert soak_driver._owned_socket_fd_count(ports) == 1
        client = socket.create_connection(owned.getsockname())
        accepted, _ = owned.accept()
        assert soak_driver._owned_socket_fd_count(ports) == 3
        accepted.close()
        client.close()
        assert soak_driver._owned_socket_fd_count(ports) == 1
    finally:
        for resource in (client, accepted, owned, unrelated):
            if resource is not None:
                resource.close()
        os.close(read_fd)
        os.close(write_fd)


def test_leaked_run_owned_sockets_fail_the_stability_criterion() -> None:
    """Negative control through the real criterion (MOR-3575).

    One leaked run-owned socket FAILs the criterion — the in-process
    owned-socket comparison is exact, no tolerance — and registers its
    exact delta of one. An unrelated listener socket and a pipe between
    the probes change nothing: the count returns to pre and the verdict
    to PASS once the leak closes.
    """
    owned = _listener(backlog=8)
    ports = frozenset({owned.getsockname()[1]})
    unrelated = _listener()
    read_fd, write_fd = os.pipe()
    leaks: list[socket.socket] = []
    try:
        pre = soak_driver._owned_socket_fd_count(ports)
        leaks.append(socket.create_connection(owned.getsockname()))
        one = soak_driver._owned_socket_fd_count(ports)
        assert one == pre + 1
        one_leak = _stability_criteria_for(pre, one, 25, 25)
        assert one_leak["fdsStability"]["checks"][0]["delta"] == 1
        assert one_leak["fdsStability"]["status"] == "FAIL"
        leaks[0].close()
        leaks.clear()
        post = soak_driver._owned_socket_fd_count(ports)
        assert post == pre  # the unrelated listener and pipe never counted
        assert (
            _stability_criteria_for(pre, post, 25, 25)["fdsStability"]["status"]
            == "PASS"
        )
    finally:
        for leak in leaks:
            leak.close()
        owned.close()
        unrelated.close()
        os.close(read_fd)
        os.close(write_fd)


def _module_linger(module_name: str) -> Any:
    """A linger coroutine whose defining module is ``module_name`` (an
    ``exec`` stand-in for a product-module task; no product code runs)."""
    namespace: dict[str, Any] = {"__name__": module_name}
    exec(
        "async def linger():\n    import asyncio\n    await asyncio.Event().wait()\n",
        namespace,
    )
    return namespace["linger"]


class _OverlayWeb:
    """A minimal web object the overlay can install on (methods live on
    the class, so ``install`` sees a clean instance ``vars``);
    ``_serve_runtime`` writes a real HTTP response over the socket."""

    _radio = None
    _reconnects_total = 0

    def _runtime_process_payload(self) -> dict[str, Any]:
        return {"rssBytes": 1, "openFds": 9, "asyncioTasks": 3}

    async def _serve_runtime(
        self, writer: Any, headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(
            {"pid": os.getpid(), "process": self._runtime_process_payload()}
        ).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()


async def test_leaked_run_owned_tasks_fail_the_stability_criterion() -> None:
    """Production selector, no patched constants (MOR-3575): a real
    ``_RuntimeTaskAdapter`` baseline counts each leaked run-owned
    standard-library task (``asyncio.sleep``-style helpers) exactly, and
    the criterion FAILs on the smallest over-tolerance leak of three —
    the reconnect's own task rebuild churns the count by up to two in
    both directions, so one leaked task is under the count criterion's
    floor (measured on the end-to-end runs; see
    ``IN_PROCESS_TASK_STABILITY_TOLERANCE``). A matching-product-module
    task predating the run never enters the population; the overlay
    reports the same count.
    """

    foreign = asyncio.create_task(_module_linger("rigplane.core.transport")())
    leaks: list[asyncio.Task[None]] = []
    adapter: soak_driver._RuntimeTaskAdapter | None = None
    try:
        stack = SimpleNamespace(
            web=_OverlayWeb(), radio=SimpleNamespace(), rigctld=SimpleNamespace()
        )
        adapter = soak_driver._RuntimeTaskAdapter(stack, None)
        adapter.install()
        pre = len(adapter.owned_task_population())
        assert pre == 0  # the product-module task predates the run
        leaks.append(asyncio.create_task(asyncio.sleep(3600.0)))
        assert len(adapter.owned_task_population()) == pre + 1
        for _ in range(soak_driver.IN_PROCESS_TASK_STABILITY_TOLERANCE):
            leaks.append(asyncio.create_task(asyncio.sleep(3600.0)))
        post = len(adapter.owned_task_population())
        assert post == pre + 1 + soak_driver.IN_PROCESS_TASK_STABILITY_TOLERANCE
        assert (
            _stability_criteria_for(20, 20, pre, post)["tasksStability"]["status"]
            == "FAIL"
        )
        assert stack.web._runtime_process_payload()["asyncioTasks"] == post
    finally:
        for task in leaks:
            task.cancel()
        foreign.cancel()
        await asyncio.gather(foreign, *leaks, return_exceptions=True)
        if adapter is not None:
            adapter.close()


class _LiveProbeStack:
    """The live probe path in miniature (MOR-3575, round 2): one
    ``asyncio.start_server`` with ``WebServer``'s per-request lifecycle
    (a task per connection, the wrapped ``_serve_runtime`` awaited, the
    connection closed in a ``finally``), a real aiohttp session, and a
    second owned listener as the leak target. ``serving["up"] = False``
    answers 503 — the runtime-payload outage that switches ``sample``
    onto its driver-side fallback."""

    def __init__(self) -> None:
        self.serving = {"up": True}
        self.web = _OverlayWeb()
        # Headroom over the largest leak these tests make (three
        # never-accepted connections in the outage regression).
        self.leak_listener = _listener(
            backlog=soak_driver.IN_PROCESS_TASK_STABILITY_TOLERANCE + 2
        )
        self.leak_addr = self.leak_listener.getsockname()
        self.adapter: soak_driver._RuntimeTaskAdapter | None = None
        self.sampler: soak_driver.ProcessMetricsSampler | None = None
        self._server: asyncio.AbstractServer | None = None
        self._session: aiohttp.ClientSession | None = None
        self.hold_probe_close = False
        self.probe_closing = asyncio.Event()
        self.release_probe_close = asyncio.Event()
        self._handlers: set[asyncio.Task[Any]] = set()

    async def start(self) -> "_LiveProbeStack":
        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            task = asyncio.current_task()
            assert task is not None
            self._handlers.add(task)
            try:
                request = await reader.readline()
                while line := await reader.readline():
                    if line in (b"\r\n", b"\n"):
                        break
                path = request.decode("ascii", "replace").split(" ")[1:2]
                if self.serving["up"] and path == ["/api/v1/runtime"]:
                    await self.web._serve_runtime(writer, {})
                elif self.hold_probe_close and path == ["/api/v1/runtime"]:
                    writer.write(
                        b"HTTP/1.1 503 Unavailable\r\nContent-Length: 2\r\n"
                        b"Connection: close\r\n\r\n{}"
                    )
                    await writer.drain()
                    self.probe_closing.set()
                    await self.release_probe_close.wait()
                else:
                    status = "200 OK" if self.serving["up"] else "503 Unavailable"
                    writer.write(
                        f"HTTP/1.1 {status}\r\nContent-Length: 2\r\n"
                        "Connection: close\r\n\r\n{}".encode()
                    )
                    await writer.drain()
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                finally:
                    self._handlers.discard(task)

        self._server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        stack = SimpleNamespace(
            web=self.web,
            radio=SimpleNamespace(),
            rigctld=SimpleNamespace(),
            web_port=port,
            sim=SimpleNamespace(control_port=self.leak_addr[1]),
        )
        self.adapter = soak_driver._RuntimeTaskAdapter(stack, None)
        self.adapter.install()
        self._session = aiohttp.ClientSession(
            request_class=soak_driver._ProbeClientRequest
        )
        self.sampler = soak_driver.ProcessMetricsSampler(
            self._session, f"http://127.0.0.1:{port}"
        )
        self.sampler._runtime_task_adapter = self.adapter
        return self

    async def probe(
        self, t_s: float
    ) -> tuple[soak_driver.ProcessSample, tuple[str, str]]:
        """One sampled probe plus the (fds, tasks) route it really used."""
        assert self.sampler is not None
        capture = soak_driver._ProbeDiagnostics().begin("pre")
        sample = await self.sampler.sample(t_s, capture)
        selections = capture.selections or {}
        return sample, (
            selections["fds"]["route"],
            selections["asyncioTasks"]["route"],
        )

    async def aclose(self) -> None:
        self.release_probe_close.set()
        if self._session is not None:
            await self._session.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        await asyncio.gather(*self._handlers)
        if self.adapter is not None:
            self.adapter.close()
        self.leak_listener.close()


@pytest.mark.parametrize("slow_probe_close", [False, True])
async def test_probe_overhead_cannot_mask_a_real_leak(slow_probe_close: bool) -> None:
    """The probe's own instruments stay out of the measured population
    (MOR-3575 round 2): over the whole live HTTP path, a leak of the
    smallest detectable size — one owned socket, the exact in-process
    comparison — still fails the criterion when the pre probe rides the
    runtime route and the post probe switches to the fallback."""
    live = await _LiveProbeStack().start()
    leaks: list[socket.socket] = []
    try:
        pre, routes = await live.probe(1.0)
        assert routes == ("runtime", "runtime")
        leaks.append(socket.create_connection(live.leak_addr))
        live.serving["up"] = False
        live.hold_probe_close = slow_probe_close
        post, routes = await live.probe(2.0)
        assert routes == ("driver", "driver")
        assert post.fds == pre.fds + 1
        assert post.asyncio_tasks == pre.asyncio_tasks
        assert (
            _stability_criteria_for(
                pre.fds, post.fds, pre.asyncio_tasks, post.asyncio_tasks
            )["fdsStability"]["status"]
            == "FAIL"
        )
    finally:
        for sock in leaks:
            sock.close()
        await live.aclose()


@pytest.mark.parametrize(
    ("leaked_fds", "leaked_tasks"),
    [(0, 0), (1, 0), (0, soak_driver.IN_PROCESS_TASK_STABILITY_TOLERANCE + 1)],
)
async def test_fallback_pre_runtime_post_excludes_slow_probe_close(
    leaked_fds: int, leaked_tasks: int
) -> None:
    live = await _LiveProbeStack().start()
    leaks: list[socket.socket] = []
    leak_tasks: list[asyncio.Task[None]] = []
    try:
        assert live.adapter is not None
        baseline_fds = live.adapter.owned_fd_count()
        live.serving["up"] = False
        live.hold_probe_close = True
        pre, routes = await live.probe(1.0)
        assert routes == ("driver", "driver")
        assert live.probe_closing.is_set()
        assert not live.release_probe_close.is_set()
        handlers = set(live._handlers)
        assert len(handlers) == 1
        assert all(not task.done() for task in handlers)
        assert live.adapter.owned_fd_count() == baseline_fds + 2
        assert pre.fds == baseline_fds
        live.release_probe_close.set()
        await asyncio.gather(*handlers)
        live.serving["up"] = True
        for _ in range(leaked_fds):
            leaks.append(socket.create_connection(live.leak_addr))
        for _ in range(leaked_tasks):
            leak_tasks.append(asyncio.create_task(_parked()))
        post, routes = await live.probe(2.0)
        assert routes == ("runtime", "runtime")
        verdict = _stability_criteria_for(
            pre.fds, post.fds, pre.asyncio_tasks, post.asyncio_tasks
        )
        assert verdict["fdsStability"]["status"] == ("FAIL" if leaked_fds else "PASS")
        assert verdict["fdsStability"]["checks"][0]["delta"] == leaked_fds
        assert verdict["tasksStability"]["status"] == (
            "FAIL" if leaked_tasks else "PASS"
        )
        assert post.asyncio_tasks == pre.asyncio_tasks + leaked_tasks
    finally:
        for sock in leaks:
            sock.close()
        for task in leak_tasks:
            task.cancel()
        await asyncio.gather(*leak_tasks, return_exceptions=True)
        await live.aclose()


async def test_runtime_outage_keeps_one_owned_population_and_verdict() -> None:
    """In this fixture an HTTP 503 and recovery preserve owned counts.

    Each sample asserts its runtime/driver route. After recovery, socket
    and task leaks of the task tolerance + 1 fail both stability criteria.
    """
    live = await _LiveProbeStack().start()
    leaks: list[socket.socket] = []
    leak_tasks: list[asyncio.Task[None]] = []
    try:
        up, routes = await live.probe(1.0)
        assert routes == ("runtime", "runtime")
        live.serving["up"] = False
        down, routes = await live.probe(2.0)
        assert routes == ("driver", "driver")
        assert (down.fds, down.asyncio_tasks) == (up.fds, up.asyncio_tasks)
        live.serving["up"] = True
        recovered, routes = await live.probe(3.0)
        assert routes == ("runtime", "runtime")
        leak_size = soak_driver.IN_PROCESS_TASK_STABILITY_TOLERANCE + 1
        for _ in range(leak_size):
            leaks.append(socket.create_connection(live.leak_addr))
            leak_tasks.append(asyncio.create_task(_parked()))
        live.serving["up"] = False
        post, routes = await live.probe(4.0)
        assert routes == ("driver", "driver")
        assert (post.fds, post.asyncio_tasks) == (
            recovered.fds + leak_size,
            recovered.asyncio_tasks + leak_size,
        )
        verdict = _stability_criteria_for(
            recovered.fds, post.fds, recovered.asyncio_tasks, post.asyncio_tasks
        )
        assert verdict["fdsStability"]["status"] == "FAIL"
        assert verdict["tasksStability"]["status"] == "FAIL"
    finally:
        for sock in leaks:
            sock.close()
        for task in leak_tasks:
            task.cancel()
        await asyncio.gather(*leak_tasks, return_exceptions=True)
        await live.aclose()
    assert "_runtime_process_payload" not in vars(live.web)


@pytest.mark.parametrize("leaked_fds", [0, 1])
async def test_replay_joins_its_server_retirement_before_the_probe(
    monkeypatch: pytest.MonkeyPatch,
    leaked_fds: int,
) -> None:
    driver = soak_driver.SoakDriver(
        _smoke_config(duration_s=3600), "", "127.0.0.1:7002", SimpleNamespace()
    )
    clock = VirtualClock()
    clock.scope_to(monkeypatch, soak_driver)
    monkeypatch.setattr(soak_driver.asyncio, "sleep", asyncio.sleep)
    driver._t0 = clock()
    driver._connection_state = "connected"
    client_closed = asyncio.Event()
    retirement_started = asyncio.Event()
    release_server = asyncio.Event()
    release_unrelated = asyncio.Event()
    socket_open = True
    leaked = 0
    readings: list[int] = []

    def writer_for(local: int, peer: int) -> Mock:
        writer = Mock(spec=asyncio.StreamWriter)
        writer.get_extra_info.side_effect = lambda name: {
            "sockname": ("127.0.0.1", local),
            "peername": ("127.0.0.1", peer),
        }.get(name)
        return writer

    client = writer_for(7001, 7002)
    client.close.side_effect = client_closed.set

    async def client_wait_closed() -> None:
        assert client_closed.is_set()

    client.wait_closed.side_effect = client_wait_closed

    async def retire(writer: Any, unrelated: bool = False) -> None:
        nonlocal socket_open
        if unrelated:
            await release_unrelated.wait()
        else:
            await client_closed.wait()
            retirement_started.set()
            await release_server.wait()
            socket_open = False

    server = asyncio.create_task(retire(writer_for(7002, 7001)))
    unrelated = asyncio.create_task(retire(writer_for(7002, 7003), True))
    adapter = soak_driver._RuntimeTaskAdapter(
        SimpleNamespace(rigctld=SimpleNamespace(_client_tasks={server, unrelated})),
        None,
    )
    driver._runtime_task_adapter = adapter

    async def open_connection(*args: Any) -> tuple[None, Mock]:
        return None, client

    async def command(
        writer: Any, reader: Any, cmd: str, extra_lines: int = 0
    ) -> list[str]:
        return {"f": ["14074000"], "m": ["USB", "0"], "t": ["0"]}.get(cmd, ["RPRT 0"])

    async def sample(elapsed: float) -> soak_driver.ProcessSample:
        fds = 20 + int(socket_open) + leaked
        readings.append(fds)
        return soak_driver.ProcessSample(elapsed, 1024, fds, 35, "connected")

    monkeypatch.setattr(soak_driver.asyncio, "open_connection", open_connection)
    monkeypatch.setattr(driver, "_rigctld_cmd", command)

    # This fixture has no web stack; the real adapter still selects the
    # replay's server task by the writer's endpoint pair.
    async def no_web_work() -> None:
        pass

    monkeypatch.setattr(adapter, "wait_for_transient_work", no_web_work)
    driver._sampler = SimpleNamespace(sample=sample)
    replay = asyncio.create_task(
        driver._run_periodic("rigctld", 3600, driver._rigctld_replay_once)
    )
    probe = None
    try:
        await await_until(
            retirement_started.is_set, description="the server holding its socket open"
        )
        probe = asyncio.create_task(driver._stability_probe())
        await await_until(
            lambda: probe.done() or driver._transient_paused,
            description="the probe pausing admission or finishing",
        )
        assert not readings, f"sampled before server retirement: {readings}"
        assert driver._transient_paused
        assert not probe.done()
        release_server.set()
        async with asyncio.timeout(5.0):
            pre = await probe
        assert pre.fds == 20
        assert server.done()
        assert not unrelated.done()
        leaked = leaked_fds
        post = await driver._stability_probe("post")
        criterion = _stability_criteria_for(
            pre.fds, post.fds, pre.asyncio_tasks, post.asyncio_tasks
        )["fdsStability"]
        details = f"pre.fds={pre.fds}, post.fds={post.fds}, criterion={criterion}"
        assert criterion["status"] == ("FAIL" if leaked_fds else "PASS"), details
        assert criterion["checks"][0]["delta"] == leaked_fds, details
    finally:
        release_server.set()
        release_unrelated.set()
        tasks = [replay, server, unrelated, *([probe] if probe else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        adapter.close()


@pytest.mark.parametrize("leaked_fds", [0, 2])
async def test_stability_probe_drains_replay_without_hiding_socket_leaks(
    monkeypatch: pytest.MonkeyPatch, leaked_fds: int
) -> None:
    baseline = frozenset(asyncio.all_tasks())
    stack = await soak_driver._start_simulator_stack()
    adapter = soak_driver._RuntimeTaskAdapter(stack, None, baseline)
    adapter.install()
    tasks: list[asyncio.Task[Any]] = []
    leaks: list[asyncio.StreamWriter] = []
    release = asyncio.Event()
    replay_open = asyncio.Event()
    replay_done = asyncio.Event()
    try:
        async with aiohttp.ClientSession(
            request_class=soak_driver._ProbeClientRequest
        ) as session:
            driver = soak_driver.SoakDriver(
                _smoke_config(duration_s=3600),
                f"http://127.0.0.1:{stack.web_port}",
                f"127.0.0.1:{stack.rigctld_port}",
                stack.sim,
            )
            # Elapsed time and every deadline the driver computes read the
            # shared virtual clock from here on; the constructor's _t0 of
            # 0.0 already anchors elapsed time at the clock's start, so no
            # wall-clock read is needed. The loop stays real: the full
            # simulator stack (radio pollers, unsolicited CI-V) needs real
            # timers to make progress, but every timer on this path outlives
            # the test, so none of them gates an assertion.
            clock = VirtualClock()
            clock.scope_to(monkeypatch, soak_driver)
            driver._connection_state = "connected"
            driver._runtime_task_adapter = adapter
            driver._sampler = soak_driver.ProcessMetricsSampler(
                session, driver._base_url
            )
            driver._sampler._runtime_task_adapter = adapter
            command = driver._rigctld_cmd

            async def held_command(
                writer: asyncio.StreamWriter,
                reader: asyncio.StreamReader,
                cmd: str,
                extra_lines: int = 0,
            ) -> list[str]:
                reply = await command(writer, reader, cmd, extra_lines)
                if not replay_open.is_set():
                    replay_open.set()
                    await release.wait()
                return reply

            async def replay() -> None:
                await driver._rigctld_replay_once()
                replay_done.set()

            monkeypatch.setattr(driver, "_rigctld_cmd", held_command)
            tasks.append(
                asyncio.create_task(
                    driver._run_periodic("rigctld", 3600, replay),
                    name="soak-test-replay",
                )
            )
            async with asyncio.timeout(30.0):
                await replay_open.wait()
                pre_task = asyncio.create_task(
                    driver._stability_probe(), name="soak-test-pre"
                )
                tasks.append(pre_task)
                # Without the barrier, retain the replay through the whole pre
                # trio; with it, release as soon as admission has paused.
                # The wait ends when the probe finishes either way, so a
                # pause that flips back before this resumes cannot wedge it.
                await await_until(
                    lambda: (
                        pre_task.done() or getattr(driver, "_transient_paused", False)
                    ),
                    description="the pre probe finishing or pausing admission",
                )
                release.set()
                await replay_done.wait()
                pre = await pre_task
                assert driver._counts["rigctldReplays"] == 1
                if leaked_fds:
                    reader, writer = await asyncio.open_connection(
                        "127.0.0.1", stack.rigctld_port
                    )
                    leaks.append(writer)
                    assert await command(writer, reader, "t") == ["0"]
                post = await driver._stability_probe("post")
            criterion = _stability_criteria_for(
                pre.fds, post.fds, pre.asyncio_tasks, post.asyncio_tasks
            )["fdsStability"]
            details = f"pre.fds={pre.fds}, post.fds={post.fds}, criterion={criterion}"
            assert criterion["status"] == ("FAIL" if leaked_fds else "PASS"), details
            assert criterion["checks"][0]["delta"] == leaked_fds, details
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for writer in leaks:
            writer.close()
            await writer.wait_closed()
        adapter.close()
        await stack.aclose()


async def test_stability_probe_defers_new_periodic_actions_until_trio_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = await _LiveProbeStack().start()
    driver = soak_driver.SoakDriver(
        _smoke_config(), "", "", SimpleNamespace(fault_plan=None)
    )
    # Elapsed time and every deadline the driver computes read the shared
    # virtual clock from here on; the constructor's _t0 of 0.0 already
    # anchors elapsed time at the clock's start, so no wall-clock read is
    # needed. The loop stays real: the live probe stack answers over real
    # sockets, but every timer on this path (the 40 s quiesce bound, the 5 s
    # fetch bound) outlives the test, so none of them gates an assertion.
    clock = VirtualClock()
    clock.scope_to(monkeypatch, soak_driver)
    driver._sampler = live.sampler
    sampling = asyncio.Event()
    finish = asyncio.Event()
    scheduled = asyncio.Event()
    acted = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []
    assert live.sampler is not None
    sample = live.sampler.sample

    async def held_sample(t_s: float) -> soak_driver.ProcessSample:
        sampling.set()
        await finish.wait()
        assert not acted.is_set()
        return await sample(t_s)

    async def action() -> None:
        acted.set()

    async def periodic() -> None:
        scheduled.set()
        await driver._run_periodic("metrics", 3600, action)

    monkeypatch.setattr(live.sampler, "sample", held_sample)
    try:
        async with asyncio.timeout(5.0):
            probe = asyncio.create_task(
                driver._stability_probe(), name="soak-test-probe"
            )
            tasks.append(probe)
            await sampling.wait()
            tasks.append(asyncio.create_task(periodic(), name="soak-test-metrics"))
            await scheduled.wait()
            finish.set()
            await probe
            await acted.wait()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await live.aclose()


@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
@virtual_clock  # type: ignore[untyped-decorator]
async def test_stability_drain_is_bounded_and_restores_admission(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    """A stuck drain ends the probe without wedging admission.

    Elapsed time and the quiesce deadline read the shared virtual clock
    (the constructor's _t0 of 0.0 anchors it), and the loop's own timers
    are virtual too, so the drain bound fires only when this test
    advances past it. The timeout case therefore cannot miss the pause:
    admission stays paused until the bound is advanced, so there is no
    poll loop to lose the race with. The cancel case interrupts only
    once the probe is observably inside the drain.
    """
    driver = soak_driver.SoakDriver(
        _smoke_config(), "", "", SimpleNamespace(fault_plan=None)
    )
    clock.scope_to(monkeypatch, soak_driver)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def action() -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr(
        soak_driver,
        "_TRANSIENT_DRAIN_TIMEOUT_S",
        0.05 if interrupt == "timeout" else 30.0,
    )
    traffic = asyncio.create_task(driver._run_periodic("rigctld", 3600, action))
    probe: asyncio.Task[Any] | None = None
    try:
        await await_until(entered.is_set, description="the periodic action parking")
        probe = asyncio.create_task(driver._stability_probe())
        if interrupt == "timeout":
            # Expire the virtual drain bound while admission is paused:
            # the probe must time out instead of draining.
            await clock.elapse(soak_driver._TRANSIENT_DRAIN_TIMEOUT_S + 0.01)
        else:
            # Interrupt only once the probe is inside the drain, so the
            # restore assertions below observe a real interruption.
            await await_until(
                lambda: driver._transient_paused,
                description="the probe pausing admission",
            )
            probe.cancel()
        expected = TimeoutError if interrupt == "timeout" else asyncio.CancelledError
        with pytest.raises(expected):
            await probe
        assert not driver._transient_paused
        assert not driver._transient_condition.locked()
        assert driver._transient_active == 1
    finally:
        release.set()
        traffic.cancel()
        if probe is not None:
            probe.cancel()
        await asyncio.gather(
            traffic, *([probe] if probe else []), return_exceptions=True
        )
    assert driver._transient_active == 0
