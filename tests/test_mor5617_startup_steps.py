"""Station startup diagnostics (MOR-5617).

A managed ``station`` runtime must not touch sounddevice enumeration before
it emits ``rigplane.runtime.started``, and its pre-ready steps must be
readable from the log as timed begin/end records.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import patch

import pytest

from rigplane.cli import _build_parser, _cmd_web
from rigplane.core.radio_state import RadioState
from rigplane.runtime.startup_steps import StartupStepEvent, startup_step
from rigplane.testing.timing import ManualClock, await_until


def _step_events(caplog: pytest.LogCaptureFixture) -> list[StartupStepEvent]:
    return [
        StartupStepEvent(**json.loads(record.getMessage()))
        for record in caplog.records
        if record.name == "rigplane.runtime.startup_steps"
    ]


def test_startup_step_logs_begin_end_with_elapsed_from_injected_clock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = ManualClock()
    with caplog.at_level(logging.INFO, logger="rigplane.runtime.startup_steps"):
        with startup_step("web-bind", clock=clock):
            clock.advance(0.25)
    assert _step_events(caplog) == [
        StartupStepEvent(step="web-bind", phase="begin"),
        StartupStepEvent(step="web-bind", phase="end", elapsed_ms=250.0, outcome="ok"),
    ]


def test_failing_step_logs_error_outcome_and_reraises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="rigplane.runtime.startup_steps"):
        with pytest.raises(RuntimeError, match="boom"):
            with startup_step("identity-probe", clock=ManualClock()):
                raise RuntimeError("boom")
    (begin, end) = _step_events(caplog)
    assert begin.phase == "begin"
    assert end.phase == "end"
    assert end.outcome == "error"


def test_unfinished_step_is_identifiable_by_begin_without_end(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="rigplane.runtime.startup_steps"):
        entered = startup_step("transport-open", clock=ManualClock())
        entered.__enter__()
    begins = [e for e in _step_events(caplog) if e.phase == "begin"]
    ends = [e for e in _step_events(caplog) if e.phase == "end"]
    assert [(e.step, e.phase) for e in begins] == [("transport-open", "begin")]
    assert ends == []


class _StationFakeRadio:
    # Deliberately unresolvable: WebServer._bootstrap_state_acquisition
    # then attaches no scheduler, so the initial-state gate releases at
    # once instead of waiting on a real profile's declared paths.
    model = "NO-PROFILE-FAKE"
    capabilities: set[str] = set()
    connected = radio_ready = control_connected = True

    def __init__(self) -> None:
        self.radio_state = RadioState()


class _FakePoller:
    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    async def select_vfo_a_on_connect(self, **_kwargs: Any) -> None:
        return None


def _station_args() -> Any:
    args = _build_parser().parse_args(
        ["station", "--listen", "127.0.0.1", "--port", "0", "--rigctld-port", "0"]
    )
    args.web_rigctld = False
    return args


@pytest.mark.asyncio
async def test_station_startup_skips_enumeration_and_emits_steps_in_order(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    radio = _StationFakeRadio()
    lookups: list[Any] = []
    with (
        caplog.at_level(logging.INFO),
        patch(
            "rigplane.web.web_startup.RadioPoller",
            return_value=_FakePoller(),
        ),
        patch(
            "rigplane.audio.bridge.find_loopback_device",
            side_effect=lambda *a, **k: lookups.append((a, k)) or None,
        ),
        patch(
            "rigplane._platformdirs_migration.migrate_legacy_platformdirs",
            lambda: None,
        ),
    ):
        task = asyncio.create_task(_cmd_web(radio, _station_args()))  # type: ignore[arg-type]
        seen: dict[str, bool] = {"started": False}

        def _reported() -> bool:
            if "rigplane.runtime.started" in capsys.readouterr().out:
                seen["started"] = True
            return seen["started"]

        try:
            assert await await_until(
                _reported,
                timeout=30.0,
                description="station to report started",
            )
        finally:
            task.cancel()
            assert await asyncio.wait_for(task, 10) == 0

    assert seen["started"]
    assert lookups == [], "station startup must not enumerate audio devices"
    assert [(e.step, e.phase) for e in _step_events(caplog)] == [
        ("initial-state", "begin"),
        ("initial-state", "end"),
        ("web-bind", "begin"),
        ("web-bind", "end"),
    ]
    assert all(e.outcome == "ok" for e in _step_events(caplog) if e.phase == "end")
    assert all(
        isinstance(e.elapsed_ms, float)
        for e in _step_events(caplog)
        if e.phase == "end"
    )
