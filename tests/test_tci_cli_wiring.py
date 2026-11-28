"""C4 RED: end-to-end CLI wiring for the TCI listener (MOR-3821, design 9/10.3).

The real ``_cmd_web`` wiring with ``--tci --tci-port 0`` against a
simulator-backed radio: a real ``eesdr-tci`` Listener reads the init
burst, sets a frequency and reads it back, programs DIGU, keys and
unkeys with the managed composition present (simulator, no real TX),
then stops. Start/stop twice; a busy TCI port aborts startup.
"""

from __future__ import annotations

import asyncio
import errno
import importlib
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from rigplane.core.state_pipeline_contracts import FieldPath
from rigplane.core.state_store import StateStore
from rigplane.runtime.managed_tx_authority import ManagedTxAuthority
from rigplane.runtime.managed_tx_fence import TxAbortFence
from rigplane.testing.timing import await_until
from test_managed_tx_authority import FakeConfigStore, FakeLane

from tci_adapter_stub import StubCommandQueue, StubCommandService, StubIcomRadio

pytest.importorskip("eesdr_tci", reason="mini-only dev dependency")
listener_mod = importlib.import_module("eesdr_tci.listener")

Listener = listener_mod.Listener

from rigplane.tci_adapter.server import TciAdapterServer  # noqa: E402


def _loaded_store() -> StateStore:
    from tci_adapter_stub import build_store

    return build_store(
        {
            FieldPath.active("main", "freq_mode", "freq_hz"): 14_074_000,
            FieldPath.active("main", "freq_mode", "mode"): "USB",
            FieldPath.active("main", "freq_mode", "data_mode"): 0,
            FieldPath.global_("tx_state", "split"): False,
            FieldPath.global_("operator_controls", "rit_freq"): 0,
            FieldPath.global_("tx_state", "rit_on"): False,
            FieldPath.global_("tx_state", "rit_tx"): False,
            FieldPath.global_("operator_controls", "power_level"): 0.5,
        }
    )


def _data2_radio(store: StateStore) -> StubIcomRadio:
    from tci_adapter_stub import StubProfile

    radio = StubIcomRadio(profile=StubProfile(data_mode_count=3))
    radio.mod_inputs = {2: 5}
    radio.observe_store = store
    return radio


class _E2E:
    """One wired ``_cmd_web`` run with a real TCI server underneath."""

    def __init__(self) -> None:
        self.lane = FakeLane()
        self.authority = ManagedTxAuthority(
            self.lane,
            FakeConfigStore(10.0),
            TxAbortFence(),
            provider_generation=7,
            attempt_timeout_seconds=1.0,
            retry_delay_seconds=2.0,
        )
        self.queue = StubCommandQueue()
        self.store = _loaded_store()
        self.radio = _data2_radio(self.store)
        self.service = StubCommandService()
        self.composition = SimpleNamespace(
            authority=self.authority,
            bind_state_store=AsyncMock(),
        )
        self.servers: list[TciAdapterServer] = []
        outer = self

        class RecordingTciServer(TciAdapterServer):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                outer.servers.append(self)

        self._recording = RecordingTciServer
        self.stop_event = asyncio.Event()

    def patches(self):  # type: ignore[no-untyped-def]
        from rigplane.cli import _cmd_web  # noqa: F401

        outer = self

        class FakeWebServer:
            def __init__(self, _radio: Any, _cfg: Any) -> None:
                self.command_queue = outer.queue
                self.command_service = outer.service
                self.command_state_store = outer.store

            def attach_rigctl_channel(self, _open_channel: Any) -> None:
                pass

            async def serve_forever(self, *, on_started=None):  # type: ignore[no-untyped-def]
                if on_started is not None:
                    on_started()
                await outer.stop_event.wait()

        return (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.tci_adapter.server.TciAdapterServer", self._recording),
            patch(
                "rigplane.web.web_startup.prepare_managed_tx_observation_generation",
                return_value=3,
            ),
            patch("rigplane.web.web_startup.attach_managed_tx_composition"),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        )

    async def run_web(self) -> int:
        from rigplane.cli import _build_parser, _cmd_web

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "web", "--no-rigctld", "--tci", "--tci-port", "0"]
        )
        args.web_bridge = None
        patches = self.patches()
        for entered in patches:
            entered.__enter__()
        try:
            return await _cmd_web(
                self.radio, args, managed_tx_composition=self.composition
            )
        finally:
            for entered in reversed(patches):
                entered.__exit__(None, None, None)

    async def stop_web(self, web_task: "asyncio.Task[int]") -> int:
        self.stop_event.set()
        # The web task exits on the stop event; wait for that real
        # shutdown, bounded in real time (MOR-4075). On a stuck shutdown
        # (or test cancellation) cancel the task and await it so its
        # finally restores the global patches before the error propagates.
        try:
            await await_until(
                web_task.done,
                timeout=10.0,
                description="web task to stop after the stop event",
            )
        except BaseException:
            if not web_task.done():
                web_task.cancel()
                try:
                    await web_task
                except (asyncio.CancelledError, Exception):
                    pass
            raise
        return await web_task


@pytest.fixture()
def tcp_available() -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
    except OSError as exc:
        pytest.skip(f"loopback bind unavailable: {exc}")
    finally:
        probe.close()


def _port_or_none(server: TciAdapterServer) -> int | None:
    """The bound port once the adapter has bound its socket, else None."""
    try:
        port: int = server.bound_port
    except RuntimeError:
        return None
    return port


async def _bound_port(server: TciAdapterServer) -> int:
    # The adapter binds its socket on start; wait for that real event,
    # bounded in real time (MOR-4075).
    await await_until(
        lambda: _port_or_none(server) is not None,
        timeout=10.0,
        description="TCI adapter to bind its port",
    )
    return server.bound_port


async def _drive_session(e2e: _E2E) -> None:
    # The web seat starts the TCI adapter on its own task; wait for that
    # real startup, bounded in real time (MOR-4075).
    await await_until(
        lambda: len(e2e.servers) == 1,
        timeout=5.0,
        description="TCI adapter server to appear",
    )
    server = e2e.servers[0]
    port = await _bound_port(server)
    assert server._authority is e2e.authority  # noqa: SLF001
    observed: list[tuple[object, object, object, object]] = []

    async def on_param(
        name: object, rx: object, sub_rx: object, params: object
    ) -> None:
        observed.append((name, rx, sub_rx, params))

    listener = Listener(f"ws://127.0.0.1:{port}")
    listener.add_param_listener("*", on_param)
    await listener.start()
    try:
        await listener.ready()
        await await_until(
            lambda: ("READY", None, None, None) in observed,
            timeout=5.0,
            description="READY burst to arrive",
        )
        assert ("VFO", 0, 0, 14074000) in observed
        assert ("RECEIVE_ONLY", None, None, False) in observed
        assert ("TX_ENABLE", 0, None, True) in observed

        await listener.send("vfo:0,0,14074001;")
        await await_until(
            lambda: ("VFO", 0, 0, 14074001) in observed,
            timeout=5.0,
            description="VFO echo to arrive",
        )

        await listener.send("modulation:0,DIGU;")
        await await_until(
            lambda: ("MODULATION", 0, None, "DIGU") in observed,
            timeout=5.0,
            description="MODULATION echo to arrive",
        )

        await listener.send("trx:0,true;")
        await await_until(
            lambda: ("TRX", 0, None, True) in observed,
            timeout=5.0,
            description="TRX keyed echo to arrive",
        )
        assert [e.operation.name for e in e2e.lane.effects] == ["PTT_ON"]
        snapshot = await e2e.authority.snapshot()
        from rigplane.runtime.managed_tx_state import ManagedTxIntentKind

        assert snapshot.state.intent.kind is ManagedTxIntentKind.PTT

        # The unkey seam: wait for a NEW false response after the request
        # (the init burst already contains a false), then assert authority
        # RX plus the release effect BEFORE closing the connection — the
        # disconnect handler must not be what releases the lease. Deleting
        # the unkey send below leaves the authority keyed and fails here.
        await listener.send("trx:0,false;")
        mark = len(observed)
        await await_until(
            lambda: ("TRX", 0, None, False) in observed[mark:],
            timeout=5.0,
            description="fresh TRX unkeyed echo to arrive",
        )
        snapshot = await e2e.authority.snapshot()
        from rigplane.runtime.managed_tx_state import ManagedTxIntentKind

        assert snapshot.state.intent.kind is ManagedTxIntentKind.RX
        assert e2e.authority.tx_holder_nowait() is None
    finally:
        listener.shutdown()
        try:
            await listener.wait()
        except (asyncio.CancelledError, Exception):
            pass
    snapshot = await e2e.authority.snapshot()
    from rigplane.runtime.managed_tx_state import ManagedTxIntentKind

    assert snapshot.state.intent.kind is ManagedTxIntentKind.RX


# Real socket integration: the eesdr_tci Listener handshake and the TCI
# adapter run on real loop time (protocol timers need loop.time to
# advance, so no virtual clock here — MOR-4075). Every wait is a real
# event bounded by await_until; the mark below only fires on a stuck run.
@pytest.mark.timeout(120)
async def test_tci_wiring_end_to_end(tcp_available: None) -> None:
    e2e = _E2E()
    web_task = asyncio.ensure_future(e2e.run_web())
    try:
        await _drive_session(e2e)
    finally:
        assert await e2e.stop_web(web_task) == 0
    await e2e.authority.close()


@pytest.mark.timeout(120)
async def test_tci_wiring_start_stop_twice(tcp_available: None) -> None:
    for _ in range(2):
        e2e = _E2E()
        web_task = asyncio.ensure_future(e2e.run_web())
        try:
            await _drive_session(e2e)
        finally:
            assert await e2e.stop_web(web_task) == 0
        await e2e.authority.close()


async def test_handler_uses_radio_carried_state_model_service() -> None:
    """The web seat attaches the service to the radio after listeners exist."""
    from tci_adapter_stub import make_handler

    calls: list[tuple[object, ...]] = []

    class Service:
        def ensure_fresh(self, paths, *, max_age, priority, reason):  # type: ignore[no-untyped-def]
            calls.append((tuple(paths), max_age, priority, reason))

    radio = StubIcomRadio()
    radio.state_model_service = Service()
    handler = make_handler(radio=radio, store=_loaded_store())
    outcome = await handler.on_command("vfo", ("0", "0"))
    assert outcome.to_sender == ("vfo:0,0,14074000;",)
    assert len(calls) == 1


async def test_tci_busy_port_aborts_startup(tcp_available: None) -> None:
    from rigplane.cli import _build_parser, _cmd_web

    class BusyTciServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def start(self) -> None:
            raise OSError(errno.EADDRINUSE, "Address already in use")

        async def stop(self) -> None:  # pragma: no cover - never called
            pass

    class FakeWebServer:
        def __init__(self, _radio: Any, _cfg: Any) -> None:
            self.command_state_store = object()

        async def serve_forever(self, *, on_started=None):  # type: ignore[no-untyped-def]
            raise AssertionError("web must not start when TCI fails hard")

    store = _loaded_store()
    args = _build_parser().parse_args(
        ["--host", "1.2.3.4", "web", "--no-rigctld", "--tci"]
    )
    args.web_bridge = None
    with (
        patch("rigplane.web.server.WebServer", FakeWebServer),
        patch("rigplane.tci_adapter.server.TciAdapterServer", BusyTciServer),
        patch("rigplane.cli._detect_loopback_hint", return_value=None),
    ):
        with pytest.raises(OSError) as exc_info:
            await _cmd_web(_data2_radio(store), args)
    assert exc_info.value.errno == errno.EADDRINUSE


async def test_busy_tci_port_with_rigctld_stops_rigctld(
    tcp_available: None,
) -> None:
    """P2 cli: a TCI bind failure after rigctld started still stops rigctld."""
    from rigplane.cli import _build_parser, _cmd_web

    stopped: list[str] = []

    class RecordingRigctldServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            stopped.append("rigctld")

    class BusyTciServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def start(self) -> None:
            raise OSError(errno.EADDRINUSE, "Address already in use")

        async def stop(self) -> None:  # pragma: no cover - never started
            pass

    class FakeWebServer:
        def __init__(self, _radio: Any, _cfg: Any) -> None:
            self.command_state_store = object()

        async def serve_forever(self, *, on_started=None):  # type: ignore[no-untyped-def]
            raise AssertionError("web must not start when TCI fails hard")

    store = _loaded_store()
    args = _build_parser().parse_args(["--host", "1.2.3.4", "web", "--tci"])
    args.web_bridge = None
    with (
        patch("rigplane.web.server.WebServer", FakeWebServer),
        patch("rigplane.rigctld.server.RigctldServer", RecordingRigctldServer),
        patch("rigplane.tci_adapter.server.TciAdapterServer", BusyTciServer),
        patch("rigplane.cli._detect_loopback_hint", return_value=None),
    ):
        with pytest.raises(OSError) as exc_info:
            await _cmd_web(_data2_radio(store), args)
    assert exc_info.value.errno == errno.EADDRINUSE
    assert stopped == ["rigctld"]


async def test_failing_rigctld_stop_still_stops_tci(tcp_available: None) -> None:
    """P2 cli: a failing rigctld stop must not skip the TCI shutdown."""
    from rigplane.cli import _build_parser, _cmd_web

    tci_stopped: list[str] = []

    class FailingRigctldServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            raise RuntimeError("rigctld stop boom")

    class RecordingTciServer:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            tci_stopped.append("tci")

    class FakeWebServer:
        def __init__(self, _radio: Any, _cfg: Any) -> None:
            self.command_state_store = object()

        async def serve_forever(self, *, on_started=None):  # type: ignore[no-untyped-def]
            if on_started is not None:
                on_started()
            return None

    store = _loaded_store()
    args = _build_parser().parse_args(["--host", "1.2.3.4", "web", "--tci"])
    args.web_bridge = None
    with (
        patch("rigplane.web.server.WebServer", FakeWebServer),
        patch("rigplane.rigctld.server.RigctldServer", FailingRigctldServer),
        patch("rigplane.tci_adapter.server.TciAdapterServer", RecordingTciServer),
        patch("rigplane.cli._detect_loopback_hint", return_value=None),
    ):
        with pytest.raises(RuntimeError, match="rigctld stop boom"):
            await _cmd_web(_data2_radio(store), args)
    assert tci_stopped == ["tci"]
