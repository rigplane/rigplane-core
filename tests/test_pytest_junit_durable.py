"""Durable per-shard failure record (MOR-4924).

``.github/scripts/pytest_junit_durable.py`` is loaded by the
``quick-python-tests`` legs next to the shard and worker-diagnostics
plugins. It records every failed test id as the failure happens
(atomically, so SIGKILL cannot take the names with it) and, on SIGTERM,
flushes a partial junit XML naming the failures recorded so far before
letting the signal kill the process.
"""

from __future__ import annotations

import importlib.util
import signal
import sys
import types
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / ".github/scripts/pytest_junit_durable.py"


def _load_module(name: str):
    spec = importlib.util.spec_from_file_location(name, HELPER)
    assert spec and spec.loader, f"missing helper: {HELPER}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _report(when: str, nodeid: str, failed: bool = True):
    return types.SimpleNamespace(when=when, nodeid=nodeid, failed=failed)


def _fake_signal(monkeypatch: pytest.MonkeyPatch, module):
    """Capture signal.signal installs without touching process state."""
    calls: list[tuple] = []

    def fake_install(signum, handler):
        calls.append((signum, handler))
        return None

    monkeypatch.setattr(module.signal, "signal", fake_install)
    return calls


def _configure_module(module, tmp_path: Path, monkeypatch, worker=None):
    failures = tmp_path / "pytest-failures-1.txt"
    junit = tmp_path / "pytest-junit-1.xml"
    monkeypatch.setenv("RIGPLANE_FAILURES_FILE", str(failures))
    config = types.SimpleNamespace(
        workerinput=worker,
        getoption=lambda name, default=None: (
            str(junit) if name == "junitxml" else default
        ),
    )
    return failures, junit, config


def test_failed_reports_are_recorded_incrementally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every failure lands in the file at once: a kill loses nothing."""
    module = _load_module("junit_durable_record")
    installs = _fake_signal(monkeypatch, module)
    failures, _, config = _configure_module(module, tmp_path, monkeypatch)
    module.pytest_configure(config)
    assert (signal.SIGTERM, module._on_sigterm) in installs
    module.pytest_runtest_logreport(_report("call", "tests/a.py::test_one"))
    module.pytest_runtest_logreport(_report("call", "tests/a.py::test_two"))
    module.pytest_runtest_logreport(
        _report("call", "tests/a.py::test_ok", failed=False)
    )
    lines = failures.read_text().splitlines()
    assert "tests/a.py::test_one" in lines[0]
    assert "tests/a.py::test_two" in lines[1]
    assert len(lines) == 2


def test_failure_list_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record keeps the newest failures past the cap and says so."""
    module = _load_module("junit_durable_bound")
    _fake_signal(monkeypatch, module)
    failures, _, config = _configure_module(module, tmp_path, monkeypatch)
    monkeypatch.setattr(module, "_MAX_RECORDED_FAILURES", 3)
    module.pytest_configure(config)
    for index in range(6):
        module.pytest_runtest_logreport(_report("call", f"tests/a.py::test_{index}"))
    text = failures.read_text()
    assert "tests/a.py::test_5" in text
    assert "tests/a.py::test_0" not in text
    assert "TRUNCATED" in text
    assert len(module._failures) == 3


def test_partial_junit_names_the_failures(tmp_path: Path) -> None:
    """The flushed XML names each failed test (deduped, in order)."""
    module = _load_module("junit_durable_xml")
    out = tmp_path / "partial.xml"
    module.write_partial_junit(
        out,
        [
            ("call", "tests/a.py::TestGroup::test_one"),
            ("setup", "tests/b.py::test_two"),
            ("call", "tests/a.py::TestGroup::test_one"),
        ],
    )
    root = ElementTree.parse(str(out)).getroot()
    assert root.tag == "testsuite"
    names = [case.get("name") for case in root.iter("testcase")]
    assert names == ["TestGroup::test_one", "test_two"]
    assert all(case.find("failure") is not None for case in root.iter("testcase"))
    assert root.get("failures") == "2"


def test_sigterm_flushes_junit_then_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM writes the XML naming failures so far, then still kills."""
    module = _load_module("junit_durable_sigterm")
    _fake_signal(monkeypatch, module)
    _, junit, config = _configure_module(module, tmp_path, monkeypatch)
    reraised = []
    monkeypatch.setattr(module, "_reraise", reraised.append)
    module.pytest_configure(config)
    module.pytest_runtest_logreport(_report("call", "tests/a.py::test_before_kill"))
    module._on_sigterm(signal.SIGTERM, None)
    assert junit.is_file()
    xml = junit.read_text()
    assert "test_before_kill" in xml
    assert reraised == [signal.SIGTERM]


def test_sigterm_without_failures_still_reraises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill with no failures leaves no XML behind but still dies by signal."""
    module = _load_module("junit_durable_sigterm_empty")
    _fake_signal(monkeypatch, module)
    _, junit, config = _configure_module(module, tmp_path, monkeypatch)
    reraised = []
    monkeypatch.setattr(module, "_reraise", reraised.append)
    module.pytest_configure(config)
    module._on_sigterm(signal.SIGTERM, None)
    assert not junit.exists()
    assert reraised == [signal.SIGTERM]


def test_configure_is_inert_without_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No env, no --junitxml: the plugin installs no signal handler."""
    module = _load_module("junit_durable_inert")
    installs = _fake_signal(monkeypatch, module)
    monkeypatch.delenv("RIGPLANE_FAILURES_FILE", raising=False)
    config = types.SimpleNamespace(
        workerinput=None, getoption=lambda name, default=None: default
    )
    module.pytest_configure(config)
    assert installs == []
    assert module._failures_path is None and module._junit_path is None


def test_configure_skips_xdist_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workers only forward reports; the controller owns the durable files."""
    module = _load_module("junit_durable_worker")
    installs = _fake_signal(monkeypatch, module)
    _, _, config = _configure_module(
        module, tmp_path, monkeypatch, worker={"workerid": "gw0"}
    )
    module.pytest_configure(config)
    assert installs == []
    assert module._failures_path is None and module._junit_path is None
