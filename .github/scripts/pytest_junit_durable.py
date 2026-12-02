"""Durable per-shard failure record for the quick CI matrix (MOR-4924).

Loaded exactly like ``pytest_shard`` and ``pytest_worker_diagnostics``:
the CI step puts this directory on ``PYTHONPATH`` and passes
``-p pytest_junit_durable`` next to ``--junitxml=pytest-junit-$SHARD.xml``,
with ``RIGPLANE_FAILURES_FILE`` naming the incremental failures file.

Two mechanisms, both controller-side only (xdist workers only forward
reports; the controller owns the durable files):

- every failed report is recorded to the failures file immediately via
  an atomic rewrite, so even SIGKILL or a job timeout leaves the names
  of the tests that failed before the kill;
- on SIGTERM the handler flushes a partial junit XML (same path as
  ``--junitxml``) naming the failures recorded so far, then restores the
  default disposition and re-raises so the process still dies by signal.

Without ``RIGPLANE_FAILURES_FILE`` and without ``--junitxml`` the plugin
is inert: it records nothing and installs no handler.
"""

from __future__ import annotations

import os
from pathlib import Path
import signal
import xml.etree.ElementTree as ElementTree


_MAX_RECORDED_FAILURES = 4096

_failures: list[tuple[str, str]] = []
_dropped = 0
_failures_path: Path | None = None
_junit_path: Path | None = None


def record_failure(when: str, nodeid: str) -> None:
    """Append a failure to the ring and rewrite the failures file."""
    global _dropped
    _failures.append((str(when), str(nodeid)))
    overflow = len(_failures) - _MAX_RECORDED_FAILURES
    if overflow > 0:
        del _failures[:overflow]
        _dropped += overflow
    if _failures_path is None:
        return
    try:
        text = "".join(
            f"{item_when} {item_nodeid}\n" for item_when, item_nodeid in _failures
        )
        if _dropped:
            text = (
                f"# TRUNCATED: {_dropped} oldest failures omitted"
                f" (cap {_MAX_RECORDED_FAILURES})\n" + text
            )
        tmp = _failures_path.with_name(_failures_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, _failures_path)
    except BaseException:
        pass


def write_partial_junit(path: Path, failures: list[tuple[str, str]]) -> Path:
    """Write a junit XML naming each failed node id (deduped, in order)."""
    suite = ElementTree.Element(
        "testsuite",
        {
            "name": "pytest",
            "tests": "0",
            "failures": "0",
            "errors": "0",
            "skipped": "0",
        },
    )
    suite.append(
        ElementTree.Comment("partial: runner killed before the session finished")
    )
    seen: set[str] = set()
    count = 0
    for when, nodeid in failures:
        name = str(nodeid)
        if name in seen:
            continue
        seen.add(name)
        count += 1
        classname, separator, short = name.partition("::")
        case = ElementTree.SubElement(
            suite,
            "testcase",
            {
                "classname": classname if separator else "",
                "name": short if separator else name,
            },
        )
        failure = ElementTree.SubElement(
            case, "failure", {"message": f"failed during {when}"}
        )
        failure.text = name
    suite.set("tests", str(count))
    suite.set("failures", str(count))
    path = Path(path)
    if path.parent != Path("."):
        path.parent.mkdir(parents=True, exist_ok=True)
    ElementTree.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)
    return path


def _reraise(signum: int) -> None:
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _on_sigterm(signum: int, frame) -> None:
    try:
        if _junit_path is not None and _failures:
            write_partial_junit(_junit_path, list(_failures))
    except BaseException:
        pass
    finally:
        _reraise(signum)


def pytest_configure(config) -> None:
    global _failures_path, _junit_path, _dropped
    try:
        if getattr(config, "workerinput", None) is not None:
            return
        _failures.clear()
        _dropped = 0
        failures = os.environ.get("RIGPLANE_FAILURES_FILE")
        try:
            junit = config.getoption("junitxml", default=None)
        except (ValueError, AttributeError):
            junit = None
        _failures_path = Path(failures) if failures else None
        _junit_path = Path(junit) if junit else None
        if _failures_path is not None:
            _failures_path.parent.mkdir(parents=True, exist_ok=True)
        if _failures_path is not None or _junit_path is not None:
            signal.signal(signal.SIGTERM, _on_sigterm)
    except BaseException:
        pass


def pytest_runtest_logreport(report) -> None:
    try:
        if getattr(report, "failed", False):
            record_failure(getattr(report, "when", "?"), getattr(report, "nodeid", "?"))
    except BaseException:
        pass
