#!/usr/bin/env python3
"""Repeat the replay stability test under load, retaining the first failure.

Run from an environment with the project's pytest dependencies, for example:
    python scripts/capture_soak_flake.py --count 1100 --workers 4 --load 4

Use --node to select an exact parametrized node ID. Output is written outside
the checkout by default; --output-dir can select a different directory.
This script is also loaded as a pytest plugin in each xdist worker. Its trace
changes scheduling, so a captured failure is evidence, not a frequency estimate.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import traceback

TEST = "test_stability_probe_drains_replay_without_hiding_socket_leaks"
DEFAULT_NODE = f"tests/test_soak_driver.py::{TEST}"
ROOT = Path(__file__).resolve().parent.parent


def _snapshot(frame, exc):
    """Record in the test task, before its finally closes the stack."""
    target = os.environ.get("SOAK_CAPTURE_SNAPSHOT")
    if not target:
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    path = Path(f"{target}.{worker}.{os.getpid()}")
    try:
        with path.open("a", encoding="utf-8") as out:
            out.write(f"\nException at {frame.f_code.co_filename}:{frame.f_lineno}: {exc!r}\n")
            local = frame.f_locals
            clock = local.get("clock")
            out.write(f"clock state: {vars(clock) if clock is not None else 'not created'}\n")
            for name in ("leaked_fds", "pre", "post", "criterion"):
                if name in local:
                    out.write(f"{name}: {local[name]!r}\n")
            driver = local.get("driver")
            if driver is not None:
                for name in ("_counts", "_transient_active", "_transient_paused"):
                    out.write(f"driver.{name}: {getattr(driver, name, '<missing>')!r}\n")
            for name in ("release", "replay_open", "replay_done"):
                event = local.get(name)
                if event is not None:
                    out.write(f"{name}.is_set: {event.is_set()}\n")
            try:
                loop = asyncio.get_running_loop()
                out.write(f"loop time: {loop.time()}\nEvent-loop tasks:\n")
                for task in sorted(asyncio.all_tasks(loop), key=lambda t: t.get_name()):
                    out.write(f"\n{task!r}\n")
                    for task_frame in task.get_stack():
                        out.writelines(traceback.format_stack(task_frame))
            except RuntimeError as error:
                out.write(f"No running event loop: {error}\n")
    except Exception:
        # Diagnostics must never replace the original test failure.
        traceback.print_exc()


def _trace(frame, event, arg):
    if frame.f_code.co_name != TEST:
        return None
    if event == "exception":
        kind, value, _ = arg
        # Await expressions routinely use StopIteration to deliver results.
        if not issubclass(kind, (StopIteration, StopAsyncIteration, GeneratorExit)):
            _snapshot(frame, value)
    return _trace


if __name__ != "__main__":
    import pytest

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(item):
        if item.originalname != TEST:
            yield
            return
        old_trace = sys.gettrace()
        snapshot = os.environ.get("SOAK_CAPTURE_SNAPSHOT")
        if snapshot:
            worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
            with Path(f"{snapshot}.{worker}.{os.getpid()}").open("a", encoding="utf-8") as out:
                out.write(f"nodeid: {item.nodeid}\n")
                out.write(f"parameters: {getattr(getattr(item, 'callspec', None), 'params', {})!r}\n")
        sys.settrace(_trace)
        try:
            yield
        finally:
            sys.settrace(old_trace)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--load", type=int, default=4)
    parser.add_argument(
        "--max-load-s", type=int, default=3600, help="burner lifetime cap in seconds"
    )
    parser.add_argument("--node", default=DEFAULT_NODE)
    parser.add_argument("--seed", type=int, default=1, help="first PYTHONHASHSEED")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.count < 1 or args.workers < 1 or args.load < 0 or not (0 <= args.seed <= 4294967295):
        parser.error("count/workers must be positive, load nonnegative, and seed a valid PYTHONHASHSEED")
    output = args.output_dir or Path(tempfile.mkdtemp(prefix="soak-flake-"))
    output.mkdir(parents=True, exist_ok=True)
    print(f"Capture directory: {output.resolve()}", flush=True)
    loads = []

    def stop_on_signal(signum, frame):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, stop_on_signal)
        for _ in range(args.load):
            burner = (
                "import os, sys, time\n"
                "parent = int(sys.argv[1])\n"
                "deadline = time.monotonic() + int(sys.argv[2])\n"
                "while os.getppid() == parent and time.monotonic() < deadline:\n"
                "    for _ in range(100000): pass\n"
            )
            loads.append(subprocess.Popen(
                [sys.executable, "-c", burner, str(os.getpid()), str(args.max_load_s)]
            ))
        with tempfile.TemporaryDirectory(prefix="soak-capture-") as scratch:
            scratch_path = Path(scratch)
            for iteration in range(1, args.count + 1):
                seed = (args.seed + iteration - 1) % (2**32)
                prefix = scratch_path / f"snapshot-{iteration}"
                log = scratch_path / "pytest.log"
                env = os.environ.copy()
                env["PYTHONHASHSEED"] = str(seed)
                env["SOAK_CAPTURE_SNAPSHOT"] = str(prefix)
                env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / "scripts"), env.get("PYTHONPATH", ""))))
                cmd = [sys.executable, "-m", "pytest", "-p", "capture_soak_flake", "-n", str(args.workers), "-vv", "--tb=long", args.node]
                with log.open("wb") as out:
                    result = subprocess.run(cmd, cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT, check=False)
                if result.returncode:
                    dest = output / f"failure-{iteration:06d}.txt"
                    with dest.open("w", encoding="utf-8") as out:
                        out.write(f"iteration: {iteration}\nPYTHONHASHSEED: {seed}\nselection: {args.node}\nexit code: {result.returncode}\ncommand: {shlex.join(cmd)}\n\n=== pytest output ===\n")
                        out.write(log.read_text(encoding="utf-8", errors="replace"))
                        snapshots = sorted(scratch_path.glob(prefix.name + ".*"))
                        out.write("\n=== worker snapshots (before cleanup when available) ===\n")
                        if not snapshots:
                            out.write("No test snapshot: failure may have occurred before the test call.\n")
                        for snapshot in snapshots:
                            out.write(f"\n--- {snapshot.name} ---\n")
                            out.write(snapshot.read_text(encoding="utf-8", errors="replace"))
                    print(f"Failure at iteration {iteration}: {dest.resolve()}", flush=True)
                    return 1
                for snapshot in scratch_path.glob(prefix.name + ".*"):
                    snapshot.unlink()
                print(f"Passed {iteration}/{args.count} (PYTHONHASHSEED={seed})", flush=True)
    finally:
        for process in loads:
            process.terminate()
        for process in loads:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
