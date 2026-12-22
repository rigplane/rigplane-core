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


def test_bridge_resolves_default_rigctld(monkeypatch) -> None:
    """HamlibBridge's default rigctld goes through the shared helper."""
    from rigplane import hamlib_bridge
    from rigplane.hamlib_bridge import HamlibBridge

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

    Neither the catalog loader nor the tool resolver is replaced: the real
    lookup finds the fake executable ``rigctld`` in the patched prefix.
    """
    from cli_main_harness import run_main

    homebrew = tmp_path / "opt-homebrew" / "bin"
    # A real executable: it prints the recorded ``rigctld -l`` table.
    _tool(homebrew, "rigctld").write_text(
        f'#!/bin/sh\nexec cat "{_FIXTURE}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("PATH", _BARE_PATH)
    monkeypatch.setattr(hamlib_models, "_MACOS_HOMEBREW_TOOL_DIRS", (str(homebrew),))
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


def test_bridge_keeps_absolute_path_found_on_path(monkeypatch, tmp_path: Path) -> None:
    """PATH lookup still yields the absolute path RigPlane execs, as before."""
    from rigplane.hamlib_bridge import HamlibBridge

    path_bin = tmp_path / "path-bin"
    expected = str(_tool(path_bin, "rigctld"))
    monkeypatch.setenv("PATH", str(path_bin))

    bridge = HamlibBridge(_NoRadio(), model="3078")

    assert bridge._rigctld_path == expected
