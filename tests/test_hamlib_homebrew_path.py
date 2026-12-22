"""Tests for finding Homebrew's Hamlib tools when PATH is the app default (MOR-6178).

An app started from the macOS Finder runs with
``PATH=/usr/bin:/bin:/usr/sbin:/sbin``, so Homebrew's ``rigctl``/``rigctld``
in ``/opt/homebrew/bin`` (or ``/usr/local/bin``) are invisible to a bare
``shutil.which``. ``resolve_hamlib_tool`` keeps PATH first and only falls
back to those prefixes on macOS.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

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


def _darwin_no_path(monkeypatch) -> None:
    """Simulate the Finder-launch environment: bare names miss on PATH."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda _name: None)


def test_found_on_path_keeps_bare_name(monkeypatch) -> None:
    """PATH first: behaviour is unchanged when the tool is found."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    def _fail_isfile(_path: str) -> bool:
        raise AssertionError("Homebrew prefixes must not be consulted")

    monkeypatch.setattr(hamlib_models.os.path, "isfile", _fail_isfile)

    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, stdout=_FIXTURE.read_text(encoding="utf-8"), stderr=""
        )

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)

    catalog = load_hamlib_model_catalog(tools=("rigctld",), timeout=0.1)

    assert catalog.degraded_reason is None
    assert catalog.source_tool == "rigctld"
    assert calls == [["rigctld", "-l"]]


def test_homebrew_prefix_loads_catalog(monkeypatch, tmp_path: Path) -> None:
    """Missing on PATH but present in a Homebrew prefix: the catalog loads."""
    prefix = tmp_path / "homebrew" / "bin"
    prefix.mkdir(parents=True)
    (prefix / "rigctld").write_text("#!/bin/sh\n", encoding="utf-8")
    _darwin_no_path(monkeypatch)
    monkeypatch.setattr(hamlib_models, "_MACOS_HOMEBREW_TOOL_DIRS", (str(prefix),))

    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(
            args, 0, stdout=_FIXTURE.read_text(encoding="utf-8"), stderr=""
        )

    monkeypatch.setattr(hamlib_models.subprocess, "run", fake_run)

    catalog = load_hamlib_model_catalog(tools=("rigctld",), timeout=0.1)

    expected = str(prefix / "rigctld")
    assert catalog.degraded_reason is None
    assert catalog.source_tool == "rigctld"  # the short name, not a local path
    assert calls == [[expected, "-l"]]
    assert 3073 in catalog.models


def test_in_neither_keeps_today_degraded_reason(monkeypatch) -> None:
    """Nowhere to be found: today's degraded reason stays."""
    _darwin_no_path(monkeypatch)
    monkeypatch.setattr(hamlib_models.os.path, "isfile", lambda _path: False)
    monkeypatch.setattr(
        hamlib_models.subprocess,
        "run",
        Mock(side_effect=FileNotFoundError("rigctld")),
    )

    catalog = load_hamlib_model_catalog(tools=("missing-a", "missing-b"))

    assert catalog.models == {}
    assert catalog.degraded_reason == "hamlib model list unavailable: tool not found"
    assert catalog.source_tool is None


def test_non_macos_does_not_look_in_homebrew_prefixes(monkeypatch) -> None:
    """Off macOS the Homebrew prefixes are never consulted."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    def _fail_isfile(_path: str) -> bool:
        raise AssertionError("must not touch the filesystem on other platforms")

    monkeypatch.setattr(hamlib_models.os.path, "isfile", _fail_isfile)

    assert resolve_hamlib_tool("rigctl") == "rigctl"


def test_explicit_path_is_used_as_is(monkeypatch) -> None:
    """A caller-supplied path is never rewritten, even on macOS."""
    monkeypatch.setattr(sys, "platform", "darwin")

    def _fail_which(_name: str) -> str | None:
        raise AssertionError("explicit paths skip the PATH lookup")

    monkeypatch.setattr(shutil, "which", _fail_which)

    assert resolve_hamlib_tool("/custom/bin/rigctl") == "/custom/bin/rigctl"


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
