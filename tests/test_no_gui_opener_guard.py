"""The suite-wide GUI-opener guard in ``tests/conftest.py`` (MOR-4214).

Each case runs a tiny inner project in a pytester subprocess whose conftest
imports the real ``_no_real_gui_opener`` fixture, so the guard under test is
whatever ``tests/conftest.py`` says today. A plugin loaded before that conftest
replaces the real opener with an inert stub: even a broken guard would not open
a window on the test host.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from _pytest.pytester import RunResult

ROOT = Path(__file__).resolve().parents[1]

# Loaded with ``-p`` before the inner conftest exists: whatever the guard fails
# to intercept lands here and does nothing.
_INERT_OPENER = """
from rigplane.cli import _probe

_probe.open_result_folder = lambda directory: None
"""

# The real fixture object, not a copy of its logic. A plain import leaves the
# rest of the suite conftest (helper modules, testkit plugins) out of the child.
_CONFTEST = "from tests.conftest import _no_real_gui_opener  # noqa: F401\n"

_REACHES_OPENER = "_probe.open_result_folder(tmp_path)"
_GUARD_MESSAGE = "*a test reached the real radio-probe folder opener*"


def _run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, body: str
) -> RunResult:
    # ``tests.conftest`` resolves from the repo root, its helper modules from
    # ``tests/``.
    with monkeypatch.context() as child:
        child.setenv("PYTHONPATH", os.pathsep.join((str(ROOT), str(ROOT / "tests"))))
        child.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        child.delenv("PYTEST_PLUGINS", raising=False)
        pytester.makeconftest(_CONFTEST)
        pytester.makepyfile(inert_opener=_INERT_OPENER)
        pytester.makepyfile(test_inner="from rigplane.cli import _probe\n\n" + body)
        return pytester.runpytest_subprocess(
            "-p", "inert_opener", "-p", "no:cacheprovider"
        )


def _assert_fatal(result: RunResult, **call_outcome: int) -> None:
    """The guard's verdict is reported and makes the run fail."""
    result.assert_outcomes(errors=1, **call_outcome)
    assert result.ret != 0
    result.stdout.fnmatch_lines([_GUARD_MESSAGE])


def test_plain_test_reaching_the_opener_fails_at_teardown(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = f"def test_inner(tmp_path):\n    {_REACHES_OPENER}\n"
    result = _run(pytester, monkeypatch, body)

    _assert_fatal(result, passed=1)


def test_xfail_marked_failing_body_with_opener_call_stays_fatal(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = f"""
import pytest

@pytest.mark.xfail(reason="the body is expected to fail")
def test_inner(tmp_path):
    {_REACHES_OPENER}
    assert False
"""
    result = _run(pytester, monkeypatch, body)

    _assert_fatal(result, xfailed=1)


def test_xfail_marked_passing_body_with_opener_call_stays_fatal(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = f"""
import pytest

@pytest.mark.xfail(reason="historically broken")
def test_inner(tmp_path):
    {_REACHES_OPENER}
"""
    result = _run(pytester, monkeypatch, body)

    _assert_fatal(result, xpassed=1)


def test_xfail_marked_failing_body_without_opener_call_stays_xfail(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine xfail keeps its outcome: the guard only acts on a recorded call."""
    body = """
import pytest

@pytest.mark.xfail(reason="the body is expected to fail")
def test_inner():
    assert False
"""
    result = _run(pytester, monkeypatch, body)

    result.assert_outcomes(xfailed=1)
    assert result.ret == 0
