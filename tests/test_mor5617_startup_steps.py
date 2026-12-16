"""Station startup diagnostics (MOR-5617).

A managed ``station`` runtime must not touch sounddevice enumeration before
it emits ``rigplane.runtime.started``, and its pre-ready steps must be
readable from the process output as timed begin/end JSON lines.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from fake_rigctld import FakeRigctldServer
from rigplane.backends.icom7610 import Icom7610SerialRadio
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.cli import _build_parser, _cmd_web, _run
from rigplane.core.radio_state import RadioState
from rigplane.runtime.startup_steps import (
    STARTUP_STEP_EVENT_TYPE,
    StartupStepEvent,
    startup_event_output,
    startup_step,
)
from rigplane.testing.timing import ManualClock, await_until
from test_audio_bridge import _bridge_backend
from test_icom7610_serial_radio import _FakeSerialCivLink, _freq_response_frame
from test_web_audio_tx_session import _SessionLanRadio
from test_yaesu_cat_identity_gate import _IF_FRAME, make_radio


@pytest.fixture
def _startup_output() -> Iterator[None]:
    with startup_event_output(True):
        yield


@pytest.mark.asyncio
async def test_cli_rigctld_freq_json_stdout_is_one_object(
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with FakeRigctldServer() as server:
        args = _build_parser().parse_args(
            [
                "--backend",
                "rigctld",
                "--host",
                server.host,
                "--port",
                str(server.port),
                "freq",
                "--json",
            ]
        )
        # A one-shot must also override an enclosing resident output scope.
        with startup_event_output(True):
            assert await _run(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "frequency_hz": 14_074_000,
        "frequency_mhz": 14.074,
    }


@pytest.mark.asyncio
async def test_cli_icom_serial_freq_json_stdout_is_one_object(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from rigplane.cli import _instance_guard

    device = str(tmp_path / "fake-serial")
    link = _FakeSerialCivLink()
    link.queue_response_on_send(2, _freq_response_frame(14_074_000))
    radio = Icom7610SerialRadio(device=device, civ_link=link)
    monkeypatch.setattr("rigplane.cli.create_radio", lambda config: radio)
    monkeypatch.setattr(_instance_guard, "_default_lock_dir", lambda: tmp_path)
    args = _build_parser().parse_args(
        [
            "--backend",
            "serial",
            "--model",
            "IC-7610",
            "--serial-port",
            device,
            "freq",
            "--json",
        ]
    )
    lock = _instance_guard.acquire_resident_lock(f"serial:{device}")
    assert lock is not None
    try:
        assert await _run(args) == 0
    finally:
        lock.close()
    assert link.connect_calls == 1
    # The CLI path may close the link more than once; only that it is closed matters here.
    assert link.disconnect_calls >= 1
    assert json.loads(capsys.readouterr().out) == {
        "frequency_hz": 14_074_000,
        "frequency_mhz": 14.074,
    }


@pytest.mark.parametrize(
    "error", [None, RuntimeError("boom"), asyncio.CancelledError()]
)
def test_disabled_startup_output_preserves_timing_and_exceptions(
    capsys: pytest.CaptureFixture[str],
    error: BaseException | None,
) -> None:
    ticks = iter([0.0, 0.25])

    def run_step() -> None:
        with startup_step("transport-open", clock=lambda: next(ticks)):
            if error is not None:
                raise error

    if error is None:
        run_step()
    else:
        with pytest.raises(type(error)) as raised:
            run_step()
        assert raised.value is error
    assert next(ticks, None) is None
    assert capsys.readouterr().out == ""


def test_startup_output_scope_restores_after_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        with startup_event_output(True):
            with startup_step("web-bind", clock=ManualClock()):
                raise RuntimeError("boom")
    assert len(_steps_in(capsys.readouterr().out)) == 2
    with startup_step("transport-open", clock=ManualClock()):
        pass
    assert capsys.readouterr().out == ""


def _steps_in(text: str) -> list[StartupStepEvent]:
    """Parse process-output lines into step records, skipping the rest.

    Only whole stdout lines that decode to the step event type count:
    the production CLI stderr format prefixes every log record, so a
    test that parsed log records (instead of these lines) would miss
    the wire break the supervisor sees.
    """
    events: list[StartupStepEvent] = []
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == STARTUP_STEP_EVENT_TYPE:
            events.append(StartupStepEvent(**obj))
    return events


def test_startup_step_emits_begin_end_with_elapsed_from_injected_clock(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    clock = ManualClock()
    with startup_step("web-bind", clock=clock):
        clock.advance(0.25)
    assert _steps_in(capsys.readouterr().out) == [
        StartupStepEvent(step="web-bind", phase="begin"),
        StartupStepEvent(step="web-bind", phase="end", elapsed_ms=250.0, outcome="ok"),
    ]


def test_failing_step_emits_error_outcome_and_reraises(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        with startup_step("identity-probe", clock=ManualClock()):
            raise RuntimeError("boom")
    (begin, end) = _steps_in(capsys.readouterr().out)
    assert begin.phase == "begin"
    assert end.phase == "end"
    assert end.outcome == "error"


def test_unfinished_step_is_identifiable_by_begin_without_end(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    entered = startup_step("transport-open", clock=ManualClock())
    entered.__enter__()
    begins = [e for e in _steps_in(capsys.readouterr().out) if e.phase == "begin"]
    assert [(e.step, e.phase) for e in begins] == [("transport-open", "begin")]


def test_step_lines_stay_parseable_under_production_cli_log_format(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    """Step records bypass logging, so the CLI stderr prefix cannot touch them.

    The production CLI configures its stderr handler as
    ``"%(asctime)s %(levelname)s %(message)s"`` (``main`` in
    ``cli/__init__.py``): any record still emitted through ``logging``
    would gain that prefix and break whole-line JSON parsing. With that
    exact handler installed, stdout lines still parse while stderr
    carries no step JSON.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    )
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with startup_step("web-bind", clock=ManualClock()):
            pass
    finally:
        root.removeHandler(handler)
    captured = capsys.readouterr()
    assert _steps_in(captured.out) == [
        StartupStepEvent(step="web-bind", phase="begin"),
        StartupStepEvent(step="web-bind", phase="end", elapsed_ms=0.0, outcome="ok"),
    ]
    assert STARTUP_STEP_EVENT_TYPE not in captured.err


@pytest.mark.asyncio
async def test_cancelled_step_emits_error_end_and_propagates_cancel(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    """Cancelling an awaited operation records an error end, not silence.

    The ``CancelledError`` must still propagate unchanged: the step
    records the interruption, it never swallows it.
    """
    entered = asyncio.Event()

    async def _blocked() -> None:
        with startup_step("transport-open"):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(_blocked())
    assert await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (begin, end) = _steps_in(capsys.readouterr().out)
    assert (begin.step, begin.phase) == ("transport-open", "begin")
    assert (end.step, end.phase, end.outcome) == ("transport-open", "end", "error")


def _pairs(text: str) -> list[tuple[str, str, str | None]]:
    return [(e.step, e.phase, e.outcome) for e in _steps_in(text)]


@pytest.mark.asyncio
async def test_rigctld_client_connect_emits_transport_open(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    """The rigctld client ``connect`` wrapper emits its step (MOR-5617 P1).

    Deleting the ``transport-open`` wrapper from
    ``RigctldClientRadio.connect`` leaves these records missing.
    """
    async with FakeRigctldServer() as server:
        radio = RigctldClientRadio(host=server.host, port=server.port)
        try:
            await radio.connect()
            assert radio.connected
        finally:
            await radio.disconnect()
    pairs = _pairs(capsys.readouterr().out)
    assert ("transport-open", "begin", None) in pairs
    assert ("transport-open", "end", "ok") in pairs


@pytest.mark.asyncio
async def test_icom_serial_connect_emits_transport_open_and_identity_probe(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    """The Icom serial ``connect`` wrappers emit their steps (MOR-5617 P1).

    Deleting either wrapper from the serial connect path leaves the
    matching records missing.
    """
    radio = Icom7610SerialRadio(device="/dev/ttyUSB0", civ_link=_FakeSerialCivLink())
    try:
        await radio.connect()
        assert radio.connected
    finally:
        await radio.disconnect()
    pairs = _pairs(capsys.readouterr().out)
    assert ("transport-open", "begin", None) in pairs
    assert ("transport-open", "end", "ok") in pairs
    assert ("identity-probe", "begin", None) in pairs
    assert ("identity-probe", "end", "ok") in pairs


@pytest.mark.asyncio
async def test_yaesu_cat_connect_emits_transport_open_and_identity_probe(
    capsys: pytest.CaptureFixture[str],
    _startup_output: None,
) -> None:
    """The Yaesu CAT ``connect`` wrappers emit their steps (MOR-5617 P1).

    Deleting either wrapper from the CAT connect path leaves the
    matching records missing.
    """
    radio, _transport = make_radio(
        expected_ids=("0840",), answers=["ID0840", _IF_FRAME]
    )
    try:
        await radio.connect()
        assert radio.connected
    finally:
        await radio.disconnect()
    pairs = _pairs(capsys.readouterr().out)
    assert ("transport-open", "begin", None) in pairs
    assert ("transport-open", "end", "ok") in pairs
    assert ("identity-probe", "begin", None) in pairs
    assert ("identity-probe", "end", "ok") in pairs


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


def _accumulate(lines: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    lines.extend(capsys.readouterr().out.splitlines())


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [["station"], ["web", "--managed"]])
async def test_cli_managed_start_emits_connect_and_web_steps(
    command: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("platformdirs.user_config_path", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        "rigplane._platformdirs_migration.migrate_legacy_platformdirs", lambda: None
    )
    monkeypatch.setattr(
        "rigplane.web.web_startup._await_initial_state_acquisition", AsyncMock()
    )
    lines: list[str] = []
    async with FakeRigctldServer() as backend:
        args = _build_parser().parse_args(
            [
                "--backend",
                "rigctld",
                "--host",
                backend.host,
                "--port",
                str(backend.port),
                *command,
                "--listen",
                "127.0.0.1",
                "--port",
                "0",
            ]
        )
        args.web_rigctld = False
        task = asyncio.create_task(_run(args))

        def reported() -> bool:
            _accumulate(lines, capsys)
            return "rigplane.runtime.started" in "\n".join(lines)

        try:
            assert await await_until(
                reported, timeout=30.0, description="managed CLI to report started"
            )
        finally:
            task.cancel()
            assert await asyncio.wait_for(task, 10) == 0
    _accumulate(lines, capsys)
    pairs = _pairs("\n".join(lines))
    for step in ("transport-open", "initial-state", "web-bind"):
        assert (step, "begin", None) in pairs
        assert (step, "end", "ok") in pairs


@pytest.mark.asyncio
async def test_station_startup_skips_enumeration_and_emits_steps_in_order(
    capsys: pytest.CaptureFixture[str],
) -> None:
    radio = _StationFakeRadio()
    lookups: list[Any] = []
    lines: list[str] = []
    with (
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
            _accumulate(lines, capsys)
            if "rigplane.runtime.started" in "\n".join(lines):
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
    _accumulate(lines, capsys)
    events = _steps_in("\n".join(lines))
    assert lookups == [], "station startup must not enumerate audio devices"
    assert [(e.step, e.phase) for e in events] == [
        ("initial-state", "begin"),
        ("initial-state", "end"),
        ("web-bind", "begin"),
        ("web-bind", "end"),
    ]
    assert all(e.outcome == "ok" for e in events if e.phase == "end")
    assert all(isinstance(e.elapsed_ms, float) for e in events if e.phase == "end")


@pytest.mark.asyncio
async def test_cli_web_bridge_startup_emits_audio_bridge(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI bridge wrapper emits its step around the real start (MOR-5617).

    The real ``WebServer.start_audio_bridge`` runs against a
    ``FakeAudioBackend`` loopback; deleting the ``audio-bridge`` wrapper
    from ``_cmd_web`` leaves these records missing.
    """
    from rigplane.audio import bridge as bridge_module

    backend = _bridge_backend()
    monkeypatch.setattr(bridge_module, "PortAudioBackend", lambda: backend)
    started_bridges: list[Any] = []
    real_bridge = bridge_module.AudioBridge

    class _RecordingAudioBridge(real_bridge):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            started_bridges.append(self)

    monkeypatch.setattr(bridge_module, "AudioBridge", _RecordingAudioBridge)
    radio = _SessionLanRadio()
    # The real startup gate (assert_radio_startup_ready) runs before the
    # listener binds: the fake must look connected, as a ready bench radio
    # would. The explicit bridge path under test does not consult these.
    radio.connected = True
    radio.radio_ready = True
    radio.control_connected = True
    args = _build_parser().parse_args(
        [
            "web",
            "--managed",
            "--listen",
            "127.0.0.1",
            "--port",
            "0",
            "--no-rigctld",
            "--bridge",
            "RigPlane Virtual Cable",
        ]
    )
    lines: list[str] = []
    with (
        patch(
            "rigplane.web.web_startup.RadioPoller",
            return_value=_FakePoller(),
        ),
        patch(
            "rigplane.web.web_startup._await_initial_state_acquisition",
            new=AsyncMock(),
        ),
        patch(
            "rigplane._platformdirs_migration.migrate_legacy_platformdirs",
            lambda: None,
        ),
    ):
        task = asyncio.create_task(_cmd_web(radio, args))  # type: ignore[arg-type]

        def _bridge_reported() -> bool:
            _accumulate(lines, capsys)
            # MOR-5212: cancel only once serving; earlier the cancel escapes startup.
            return "rigplane.runtime.started" in "\n".join(lines) and any(
                e.step == "audio-bridge" and e.phase == "end" and e.outcome == "ok"
                for e in _steps_in("\n".join(lines))
            )

        try:
            assert await await_until(
                _bridge_reported,
                timeout=30.0,
                description="audio bridge end record and runtime started",
            )
        finally:
            task.cancel()
            assert await asyncio.wait_for(task, 10) == 0
            for bridge in started_bridges:
                await bridge.stop()

    assert len(started_bridges) == 1
    _accumulate(lines, capsys)
    pairs = _pairs("\n".join(lines))
    assert ("audio-bridge", "begin", None) in pairs
    assert ("audio-bridge", "end", "ok") in pairs
