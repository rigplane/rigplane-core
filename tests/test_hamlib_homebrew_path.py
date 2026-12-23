"""Tests for finding Homebrew's Hamlib tools when PATH is the app default (MOR-6178).

An app started from the macOS Finder runs with
``PATH=/usr/bin:/bin:/usr/sbin:/sbin``, so Homebrew's ``rigctl``/``rigctld``
in ``/opt/homebrew/bin`` (or ``/usr/local/bin``) are invisible to a bare
``shutil.which``. ``resolve_hamlib_tool`` keeps PATH first and only falls
back to those prefixes on macOS.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from rigplane.backends import hamlib_models
from rigplane.backends.hamlib_models import (
    load_hamlib_caps,
    load_hamlib_model_catalog,
    resolve_hamlib_tool,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "hamlib_rigctl_list.txt"
_DUMP_CAPS_FIXTURE = Path(__file__).parent / "fixtures" / "hamlib_dump_caps_ts480.txt"


@pytest.fixture(autouse=True)
def _clear_catalog_cache():
    hamlib_models._CATALOG_CACHE.clear()
    yield
    hamlib_models._CATALOG_CACHE.clear()


_BARE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _tool(directory: Path, name: str, *, executable: bool = True) -> Path:
    """Write a fake Hamlib tool into ``directory`` and return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def _install(
    monkeypatch, path: Path | None, prefixes: tuple[Path, ...]
) -> list[list[str]]:
    """Pin the platform, ``PATH`` and the Homebrew prefixes; record argv runs."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("PATH", str(path) if path is not None else _BARE_PATH)
    monkeypatch.setattr(
        hamlib_models, "_MACOS_HOMEBREW_TOOL_DIRS", tuple(str(p) for p in prefixes)
    )
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, stdout=_FIXTURE.read_text(encoding="utf-8"), stderr=""
        )

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)
    return calls


def test_found_on_path_keeps_bare_name(monkeypatch, tmp_path: Path) -> None:
    """PATH first: behaviour is unchanged when the tool is found."""
    path_bin = tmp_path / "path-bin"
    _tool(path_bin, "rigctld")
    homebrew = tmp_path / "homebrew"
    _tool(homebrew, "rigctld")
    calls = _install(monkeypatch, path_bin, (homebrew,))

    catalog = load_hamlib_model_catalog(tools=("rigctld",), timeout=0.1)

    assert catalog.degraded_reason is None
    assert catalog.source_tool == "rigctld"
    assert calls == [["rigctld", "-l"]]


def test_homebrew_prefix_loads_catalog(monkeypatch, tmp_path: Path) -> None:
    """Missing on PATH but present in a Homebrew prefix: the catalog loads."""
    homebrew = tmp_path / "homebrew" / "bin"
    expected = str(_tool(homebrew, "rigctld"))
    calls = _install(monkeypatch, None, (homebrew,))

    catalog = load_hamlib_model_catalog(tools=("rigctld",), timeout=0.1)

    assert catalog.degraded_reason is None
    assert catalog.source_tool == "rigctld"  # the short name, not a local path
    assert calls == [[expected, "-l"]]
    assert 3073 in catalog.models


def test_path_tool_wins_over_homebrew_tool(monkeypatch, tmp_path: Path) -> None:
    """Every tool PATH finds is tried before any Homebrew fallback."""
    path_bin = tmp_path / "path-bin"
    _tool(path_bin, "rigctl")
    homebrew = tmp_path / "homebrew"
    _tool(homebrew, "rigctld")
    calls = _install(monkeypatch, path_bin, (homebrew,))

    catalog = load_hamlib_model_catalog(tools=("rigctld", "rigctl"), timeout=0.1)

    assert catalog.degraded_reason is None
    assert catalog.source_tool == "rigctl"
    assert calls == [["rigctl", "-l"]]


def test_order_inside_each_group_is_kept(monkeypatch, tmp_path: Path) -> None:
    """rigctld still outranks rigctl when both come from the same group."""
    homebrew_a = tmp_path / "homebrew-a"
    homebrew_b = tmp_path / "homebrew-b"
    rigctld = str(_tool(homebrew_b, "rigctld"))
    _tool(homebrew_a, "rigctl")
    calls = _install(monkeypatch, None, (homebrew_a, homebrew_b))

    catalog = load_hamlib_model_catalog(tools=("rigctld", "rigctl"), timeout=0.1)

    assert catalog.source_tool == "rigctld"
    assert calls == [[rigctld, "-l"]]


def test_non_executable_in_first_prefix_does_not_hide_second(
    monkeypatch, tmp_path: Path
) -> None:
    """A non-executable file in the first prefix is skipped, not chosen."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    _tool(first, "rigctld", executable=False)
    working = str(_tool(second, "rigctld"))
    calls = _install(monkeypatch, None, (first, second))

    catalog = load_hamlib_model_catalog(tools=("rigctld",), timeout=0.1)

    assert catalog.degraded_reason is None
    assert calls == [[working, "-l"]]


def test_in_neither_keeps_today_degraded_reason(monkeypatch, tmp_path: Path) -> None:
    """Nowhere to be found: today's degraded reason stays."""
    _install(monkeypatch, None, (tmp_path / "empty-a", tmp_path / "empty-b"))
    monkeypatch.setattr(
        hamlib_models.subprocess,
        "run",
        Mock(side_effect=FileNotFoundError("rigctld")),
    )

    catalog = load_hamlib_model_catalog(tools=("missing-a", "missing-b"))

    assert catalog.models == {}
    assert catalog.degraded_reason == "hamlib model list unavailable: tool not found"
    assert catalog.source_tool is None


def test_non_macos_does_not_look_in_homebrew_prefixes(
    monkeypatch, tmp_path: Path
) -> None:
    """Off macOS the Homebrew prefixes are never consulted."""
    homebrew = tmp_path / "homebrew"
    _tool(homebrew, "rigctl")
    _install(monkeypatch, None, (homebrew,))
    monkeypatch.setattr(sys, "platform", "linux")

    assert resolve_hamlib_tool("rigctl") == "rigctl"


def test_explicit_path_is_used_as_is(monkeypatch, tmp_path: Path) -> None:
    """A caller-supplied path is never rewritten, even on macOS."""
    _install(monkeypatch, None, ())

    assert resolve_hamlib_tool("/custom/bin/rigctl") == "/custom/bin/rigctl"


def test_source_tool_is_the_basename_for_an_explicit_path(
    monkeypatch, tmp_path: Path
) -> None:
    """Diagnostics name the tool, not a local path."""
    calls = _install(monkeypatch, None, ())
    explicit = str(_tool(tmp_path / "custom", "rigctld", executable=False))

    catalog = load_hamlib_model_catalog(tools=(explicit,), timeout=0.1)

    assert catalog.source_tool == "rigctld"
    assert calls == [[explicit, "-l"]]


def test_load_hamlib_caps_uses_resolved_tool(monkeypatch) -> None:
    """dump-caps execs the resolved tool, not the bare name."""
    monkeypatch.setattr(
        hamlib_models, "resolve_hamlib_tool", lambda name: f"/opt/homebrew/bin/{name}"
    )

    captured: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(list(args))
        assert kwargs.get("shell") is False
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="nope")

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)

    caps = load_hamlib_caps(2028)

    assert captured == [["/opt/homebrew/bin/rigctl", "-m", "2028", "--dump-caps"]]
    assert caps.degraded_reason == "dump_caps unavailable: command failed"


def test_bridge_uses_explicit_path_as_is(monkeypatch) -> None:
    """HamlibBridge honours an explicit rigctld_path without resolving."""
    from rigplane import hamlib_bridge
    from rigplane.hamlib_bridge import HamlibBridge

    def _fail_resolve(_name: str) -> str:
        raise AssertionError("explicit path must skip resolution")

    monkeypatch.setattr(hamlib_bridge, "resolve_hamlib_tool", _fail_resolve)

    bridge = HamlibBridge(_NoRadio(), model="3078", rigctld_path="/custom/bin/rigctld")

    assert bridge._rigctld_path == "/custom/bin/rigctld"


def test_bridge_resolves_default_rigctld(monkeypatch, tmp_path: Path) -> None:
    """HamlibBridge's default rigctld goes through the shared helper."""
    from rigplane import hamlib_bridge
    from rigplane.hamlib_bridge import HamlibBridge

    # A controlled PATH holding no Hamlib tools: the bridge's own
    # ``shutil.which`` must not find a machine Hamlib first.
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setattr(
        hamlib_bridge, "resolve_hamlib_tool", lambda name: f"/opt/homebrew/bin/{name}"
    )

    bridge = HamlibBridge(_NoRadio(), model="3078")

    assert bridge._rigctld_path == "/opt/homebrew/bin/rigctld"


class _NoRadio:
    """Minimal stand-in: only construction is exercised, no transport."""

    def add_raw_civ_listener(self, _callback: object) -> object:
        raise NotImplementedError

    async def send_civ_raw_fire_and_forget(self, _frame: bytes) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# The shipped command line: Finder PATH, Homebrew rigctld, --hamlib-candidates
# ---------------------------------------------------------------------------


def test_cli_discover_hamlib_candidates_from_homebrew(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """``discover --hamlib-candidates`` reports Homebrew's catalog on a Finder PATH.

    The real lookup finds the fake ``rigctld`` in the patched prefix; the
    ``-l`` query it would run answers with a recorded catalog.
    """
    from cli_main_harness import run_main

    monkeypatch.setattr("logging.basicConfig", lambda **_kwargs: None)
    homebrew = tmp_path / "opt-homebrew" / "bin"
    rigctld = _tool(homebrew, "rigctld")
    # A controlled PATH holding no Hamlib tools: a machine Hamlib must not
    # change what the fallback finds.
    _pin_homebrew_fallback(monkeypatch, tmp_path, homebrew)
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        # Like ``exec``: a tool that is nowhere raises, so ``rigctl`` cannot
        # answer for a prefix that holds only ``rigctld``.
        if not Path(args[0]).is_file():
            raise FileNotFoundError(args[0])
        calls.append(list(args))
        return subprocess.CompletedProcess(
            args, 0, stdout=_FIXTURE.read_text(encoding="utf-8"), stderr=""
        )

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)
    monkeypatch.setattr(
        "rigplane.discovery.discover_serial_radios", AsyncMock(return_value=[])
    )

    run = run_main(
        ["--json", "discover", "--serial-only", "--hamlib-candidates"],
        monkeypatch,
        capsys,
    )

    assert run.exit_code == 0, run.stderr
    payload = json.loads(run.stdout)
    catalog = payload["hamlib"]["catalog"]
    assert catalog["available"] is True
    assert catalog["sourceTool"] == "rigctld"
    assert catalog["modelCount"] > 0
    assert catalog["degradedReason"] is None
    assert calls == [[str(rigctld), "-l"]]


def test_bridge_keeps_absolute_path_found_on_path(monkeypatch, tmp_path: Path) -> None:
    """PATH lookup still yields the absolute path RigPlane execs, as before."""
    from rigplane.hamlib_bridge import HamlibBridge

    path_bin = tmp_path / "path-bin"
    expected = str(_tool(path_bin, "rigctld"))
    monkeypatch.setenv("PATH", str(path_bin))

    bridge = HamlibBridge(_NoRadio(), model="3078")

    assert bridge._rigctld_path == expected


def test_missing_first_tool_keeps_original_degraded_reason(
    monkeypatch, tmp_path: Path
) -> None:
    """A hanging PATH ``rigctl`` still reports the timeout, not ``not found``.

    ``rigctld`` is missing everywhere while ``rigctl`` is on PATH but hangs:
    the catalog must keep the original ``(rigctld, rigctl)`` order, so the
    degraded reason stays ``command timed out``.
    """
    path_bin = tmp_path / "path-bin"
    _tool(path_bin, "rigctl")
    empty_prefix = tmp_path / "empty-homebrew"
    empty_prefix.mkdir()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("PATH", str(path_bin))
    monkeypatch.setattr(
        hamlib_models, "_MACOS_HOMEBREW_TOOL_DIRS", (str(empty_prefix),)
    )

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == "rigctl":
            raise subprocess.TimeoutExpired(args, 0.1)
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)

    catalog = load_hamlib_model_catalog(tools=("rigctld", "rigctl"), timeout=0.1)

    assert catalog.models == {}
    assert catalog.degraded_reason == "hamlib model list unavailable: command timed out"
    assert catalog.source_tool is None


def _write_homebrew_tool(
    directory: Path, name: str, body: str, args_file: Path | None = None
) -> Path:
    """Write a fake Homebrew executable; it records its path and argv when asked."""
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["#!/bin/sh"]
    if args_file is not None:
        # NUL-terminated so argument boundaries survive; the rename publishes
        # the whole record at once.
        lines.append(f'printf \'%s\\000\' "$0" "$@" > "{args_file}.part"')
        lines.append(f'/bin/mv "{args_file}.part" "{args_file}"')
    lines.append(body)
    path = directory / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _recorded_argv(args_file: Path) -> list[str]:
    """The fake's own path followed by its arguments, boundaries intact."""
    return args_file.read_text(encoding="utf-8").split("\0")[:-1]


def _fake_caps_query(monkeypatch) -> list[list[str]]:
    """Answer the Hamlib ``--dump-caps`` query without a child process.

    The resolver stays real; only the synchronous query is faked, so a loaded
    machine cannot run it past the loader's own deadline. Other programs run
    as usual.
    """
    calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(args, *rest, **kwargs):
        if Path(str(args[0])).name not in ("rigctl", "rigctld"):
            return real_run(args, *rest, **kwargs)
        calls.append(list(args))
        return subprocess.CompletedProcess(
            args, 0, stdout=_DUMP_CAPS_FIXTURE.read_text(encoding="utf-8"), stderr=""
        )

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)
    return calls


def _pin_homebrew_fallback(monkeypatch, tmp_path: Path, homebrew: Path) -> None:
    """Pin platform/PATH/prefixes so only ``homebrew`` can supply Hamlib."""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir(exist_ok=True)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setattr(hamlib_models, "_MACOS_HOMEBREW_TOOL_DIRS", (str(homebrew),))


def test_cli_convert_writes_draft_from_homebrew_rigctl(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """``convert`` through the shipped CLI resolves a Homebrew ``rigctl``.

    The real lookup finds the fake ``rigctl`` in the patched prefix; the
    ``--dump-caps`` query it would run answers with a recorded fixture.
    """
    from cli_main_harness import run_main

    monkeypatch.setattr("logging.basicConfig", lambda **_kwargs: None)
    homebrew = tmp_path / "homebrew" / "bin"
    rigctl = _tool(homebrew, "rigctl")
    _pin_homebrew_fallback(monkeypatch, tmp_path, homebrew)
    calls = _fake_caps_query(monkeypatch)

    out = tmp_path / "ts480.draft.toml"
    run = run_main(["convert", "2028", "--draft-out", str(out)], monkeypatch, capsys)

    assert run.exit_code == 0, run.stderr
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert "hamlib_model_id = 2028" in text
    assert '"USB"' in text
    assert '"CW-R"' in text
    assert calls == [[str(rigctl), "-m", "2028", "--dump-caps"]]


class _FakeCivRadio:
    """Minimal async-context CI-V radio: the raw pipe the bridge needs."""

    capabilities: frozenset[str] = frozenset()
    model = "X6200"
    connected = True

    async def __aenter__(self) -> _FakeCivRadio:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def add_raw_civ_listener(self, callback: object) -> object:
        class _Subscription:
            def close(self) -> None:
                return None

        return _Subscription()

    async def send_civ_raw_fire_and_forget(self, frame: bytes) -> None:
        return None


class _FakeHamlibCheckRadio:
    """Minimal radio the shipped ``validate`` read-only checks can complete."""

    capabilities: frozenset[str] = frozenset()
    model = "X6200"
    connected = True

    async def __aenter__(self) -> _FakeHamlibCheckRadio:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get_freq(self, *args: object) -> int:
        return 14_074_000

    async def get_s_meter(self, *args: object) -> int:
        return 57


def test_cli_validate_hamlib_spawns_fallback_rigctld(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """``validate --provider hamlib`` through the shipped CLI uses the fallback.

    Neither the resolver nor ``HamlibBridge`` is replaced: the real bridge
    spawns the fake ``rigctld`` from the patched prefix, and the read-only
    hardware check completes against a fake radio. The caps query, the radio
    constructors and the TCP-ready poll are faked.
    """
    from cli_main_harness import run_main

    from rigplane.backends.config import RigctldBackendConfig
    from rigplane.cli import _validate
    from rigplane.hamlib_bridge import DEFAULT_RIGCTLD_CONF, HamlibBridge
    from rigplane.testing.timing import await_until
    from rigplane.validation.schema import CheckStatus, validate_artifact_dict

    monkeypatch.setattr("logging.basicConfig", lambda **_kwargs: None)

    homebrew = tmp_path / "homebrew" / "bin"
    args_file = tmp_path / "rigctld-args.txt"
    expected_rigctld = _write_homebrew_tool(
        homebrew, "rigctld", "exec /bin/sleep 300", args_file
    )
    rigctl = _tool(homebrew, "rigctl")
    _pin_homebrew_fallback(monkeypatch, tmp_path, homebrew)
    caps_calls = _fake_caps_query(monkeypatch)
    client_addresses: list[tuple[str, int]] = []
    ready_addresses: list[tuple[str, int]] = []
    listener_addresses: list[tuple[str, int]] = []
    open_transport = HamlibBridge.open_transport

    async def recording_open_transport(self: HamlibBridge) -> int:
        port = await open_transport(self)
        assert self._server is not None
        listener_addresses.append(self._server.sockets[0].getsockname()[:2])
        return port

    monkeypatch.setattr(HamlibBridge, "open_transport", recording_open_transport)

    def fake_create_radio(config: object) -> object:
        if isinstance(config, RigctldBackendConfig):
            client_addresses.append((config.host, config.port))
            return _FakeHamlibCheckRadio()
        return _FakeCivRadio()

    monkeypatch.setattr("rigplane.backends.factory.create_radio", fake_create_radio)

    async def fake_tcp_ready(host: str, port: int, *, timeout: float = 10.0) -> bool:
        ready_addresses.append((host, port))
        await await_until(
            args_file.exists, timeout=10.0, description="the fake rigctld's record"
        )
        return True

    monkeypatch.setattr(_validate, "_await_tcp_ready", fake_tcp_ready)
    monkeypatch.setenv("RIGPLANE_VALIDATION_ALLOW_HARDWARE", "1")

    serial_port = tmp_path / "serial"
    serial_port.write_text("", encoding="utf-8")
    run = run_main(
        [
            "--model",
            "X6200",
            "--backend",
            "serial",
            "--serial-port",
            str(serial_port),
            "validate",
            "--provider",
            "hamlib",
            "--hardware",
            "--allow-hardware",
            "--read-only",
            "--json",
        ],
        monkeypatch,
        capsys,
    )

    assert run.exit_code == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["mode"] == "hardware"
    assert payload["metadata"]["provider"] == "hamlib"
    artifact = validate_artifact_dict(payload)
    meters = [
        check
        for level in artifact.levels
        for check in level.checks
        if check.check_id == "meters.read"
    ]
    assert len(meters) == 1
    assert meters[0].status is CheckStatus.PASS, meters[0]
    assert meters[0].evidence["value"] == 57
    assert caps_calls == [[str(rigctl), "-m", "3091", "--dump-caps"]]
    launched, *arguments = _recorded_argv(args_file)
    assert launched == str(expected_rigctld)
    assert Path(launched).is_absolute()
    pairs = list(zip(arguments[::2], arguments[1::2], strict=True))
    assert sorted(flag for flag, _ in pairs) == ["-C", "-T", "-c", "-m", "-r", "-t"]
    flags = dict(pairs)
    assert flags["-m"] == "3091"
    assert flags["-c"] == "164"  # the X6200 profile's CI-V address
    assert flags["-C"] == DEFAULT_RIGCTLD_CONF
    [(back_host, back_port)] = listener_addresses
    assert back_host == "127.0.0.1"
    assert flags["-r"] == f"{back_host}:{back_port}"
    front = (flags["-T"], int(flags["-t"]))
    assert front[0] == "127.0.0.1"
    assert ready_addresses == client_addresses == [front]
