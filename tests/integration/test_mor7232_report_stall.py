"""MOR-7232 measurement, never merge: T 1 over rigctld while Core builds a report.

The real Core process (CLI, web server, rigctld) talks to a simulated IC-7300
on a pty. The simulator and the CAT client live in this test process, so a
stall of Core cannot move their clocks.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time

import pytest

from rigplane_testkit.serial.endpoints import PtyEndpoint, pty_supported
from testkit.ic7300_fakes import ic7300_profile_fake

pytestmark = [
    pytest.mark.mock_integration,
    pytest.mark.realtime(reason="measures a real Core process (bench, never merge)"),
]

LINE = (
    "2027-01-02 16:2{m}:{s:02},{ms:03} INFO rigplane.rigctld.audit "
    "AuditRecord(timestamp='2027-01-02T11:2{m}:{s:02}.{ms:03}582+00:00', "
    "client_id=4, peername='127.0.0.1:62624', cmd='{c}', long_cmd='{l}', "
    "args=(), duration_ms={d}.0, rprt=0, is_set=False, vfo=None)\n"
)
CMDS = (("v", "get_vfo"), ("f", "get_freq"), ("m", "get_mode"), ("t", "get_ptt"))


def _fill_logs(log_dir, size: int) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    for name in ("rigplane.log.2", "rigplane.log.1", "rigplane.log"):
        room = size - (300_000 if name == "rigplane.log" else 0)
        with (log_dir / name).open("w") as out:
            n = written = 0
            while written < room:
                c, long = CMDS[n % 4]
                line = LINE.format(
                    m=n % 10, s=n % 60, ms=n % 1000, c=c, l=long, d=n % 47
                )
                out.write(line)
                written += len(line)
                n += 1


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.skipif(not pty_supported(), reason="requires a PTY")
@pytest.mark.timeout(600)
@pytest.mark.parametrize(
    ("log_mib", "paced", "rivals", "switch"),
    [
        (0, "old", 2, "0.0156"),
        (0, "50:0.005:0.001", 2, "0.0156"),
        (5, "old", 2, "0.0156"),
        (5, "50:0.005:0.001", 2, "0.0156"),
        (5, "old", -1, "0.0156"),
        (5, "50:0.005:0.001", -1, "0.0156"),
        (5, "50:0.005:0.001", 0, "0.0156"),
    ],
)
async def test_ptt_while_the_report_is_built(
    tmp_path, log_mib: int, paced: str, rivals: int, switch: str
) -> None:
    gone = rivals < 0
    rivals = 2 if gone else rivals
    log_dir = tmp_path / "logs"
    if log_mib:
        _fill_logs(log_dir, log_mib * 1024 * 1024)
    fake = ic7300_profile_fake()
    endpoint = PtyEndpoint(fake)
    await endpoint.start()
    web, rig = _free_port(), _free_port()
    env = dict(
        os.environ,
        RIGPLANE_LOG_DIR=str(log_dir),
        ICOM_LOG_FILE=str(tmp_path / "core-runtime.log"),
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "cfg"),
    )
    env.pop("RIGPLANE_DISABLE_DIAGNOSTIC_LOGGING", None)
    out = (tmp_path / "core.out").open("wb")
    core = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import runpy, sys; sys.setswitchinterval(float(sys.argv.pop(1))); "
        "sys.path.insert(0, 'tests/mor7232_old'); import tune; tune.apply(sys.argv.pop(1)); "
        "runpy.run_module('rigplane', run_name='__main__', alter_sys=True)",
        switch, paced,
        "--backend", "serial", "--model", "IC-7300",
        "--serial-port", endpoint.device, "--serial-baud", "115200",
        "web", "--listen", "127.0.0.1", "--port", str(web),
        "--rigctld-port", str(rig), "--no-discovery",
        env=env, stdout=out, stderr=out,
    )
    busy: list[asyncio.subprocess.Process] = []
    if rivals:
        # A slower computer: Core shares one CPU with busy processes.
        cpu = max(os.sched_getaffinity(0))
        os.sched_setaffinity(core.pid, {cpu})
        cpus = os.sched_getaffinity(0)
        os.sched_setaffinity(0, cpus - {cpu})
        for _ in range(rivals):
            rival = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "while True: pass"
            )
            os.sched_setaffinity(rival.pid, {cpu})
            busy.append(rival)
    edges: list[tuple[float, bool]] = []
    rows: list[dict] = []
    polls: list[tuple[float, str, float]] = []
    stop = asyncio.Event()

    async def watch_ptt() -> None:
        last = fake.ptt
        while not stop.is_set():
            if fake.ptt != last:
                last = fake.ptt
                edges.append((time.monotonic(), last))
            await asyncio.sleep(0.001)

    watcher = asyncio.create_task(watch_ptt())
    preview: asyncio.Task | None = None
    tag = f"paced={paced} rivals={rivals} logs={log_mib} gone={gone}"
    try:
        deadline = time.monotonic() + 90
        while True:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", rig)
                break
            except OSError:
                assert core.returncode is None, (tmp_path / "core.out").read_text()[-3000:]
                assert time.monotonic() < deadline
                await asyncio.sleep(0.2)

        async def ask(cmd: str) -> tuple[float, float, str]:
            started = time.monotonic()
            writer.write(cmd.encode() + b"\n")
            lines = [(await asyncio.wait_for(reader.readline(), 30)).decode().strip()]
            if cmd == "m" and not lines[0].startswith("RPRT"):
                lines.append((await reader.readline()).decode().strip())
            ended = time.monotonic()
            polls.append((started, cmd, ended - started))
            return started, ended, lines[0]

        async def poll(seconds: float) -> None:
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                for cmd in ("v", "f", "m", "t"):
                    await ask(cmd)
                await asyncio.sleep(0.25)

        async def key(phase: str) -> None:
            await ask("F 14077000")
            await ask("m")
            seen = len(edges)
            down, down_reply, answer = await ask("T 1")
            await poll(0.15)
            up, up_reply, answer_up = await ask("T 0")
            await poll(0.4)
            on = [t for t, v in edges[seen:] if v]
            off = [t for t, v in edges[seen:] if not v]
            rows.append(
                dict(
                    phase=phase, answer=answer, answer_up=answer_up,
                    t1_reply_ms=round((down_reply - down) * 1000),
                    t1_radio_ms=round((on[0] - down) * 1000) if on else None,
                    t0_reply_ms=round((up_reply - up) * 1000),
                    t0_radio_ms=round((off[-1] - up) * 1000) if off else None,
                )
            )

        for _ in range(60):  # wait until the radio state is ready
            _, _, answer = await ask("t")
            _, _, freq = await ask("f")
            if answer == "0" and not freq.startswith("RPRT"):
                break
            await asyncio.sleep(0.5)
        await poll(5)
        for _ in range(15):
            await key("before")

        preview_s: list[float] = []

        async def one_preview(leave: bool = False) -> None:
            started = time.monotonic()
            r, w = await asyncio.open_connection("127.0.0.1", web)
            w.write(
                f"POST /api/v1/diagnose/preview HTTP/1.1\r\nHost: 127.0.0.1:{web}\r\n"
                "Content-Type: application/json\r\nContent-Length: 2\r\n"
                "Connection: close\r\n\r\n{}".encode()
            )
            if leave:
                await asyncio.sleep(1)
                w.close()
                return
            status = await r.readline()
            preview_s.append(time.monotonic() - started)
            print("PREVIEW", status, round(preview_s[-1], 2))
            w.close()

        async def ask_preview() -> None:
            for _ in range(2):
                if gone:
                    await one_preview(leave=True)
                await one_preview()

        preview = asyncio.create_task(ask_preview())
        await asyncio.sleep(0.2)
        while not preview.done() and len(rows) < 120:
            await key("report")
        await preview
        for _ in range(3):
            await key("after")
        for row in rows:
            if row["phase"] == "report":
                print("ROW", tag, json.dumps(row))
        for phase in ("before", "report", "after"):
            part = [r for r in rows if r["phase"] == phase]
            for name in ("t1_reply_ms", "t1_radio_ms", "t0_reply_ms", "t0_radio_ms"):
                v = sorted(r[name] for r in part if r[name] is not None)
                if v:
                    print(
                        "STAT", tag, phase, name, "n", len(v),
                        "median", v[len(v) // 2], "max", v[-1],
                    )
        print("SUMMARY", tag, "preview_s", [round(x, 2) for x in preview_s])
        slow = sorted(polls, key=lambda p: -p[2])[:12]
        print("SLOWEST", tag, [(c, round(d * 1000)) for _, c, d in slow])
    finally:
        stop.set()
        for rival in busy:
            rival.kill()
            await rival.wait()
        if rivals:
            os.sched_setaffinity(0, cpus)
        await asyncio.gather(watcher, return_exceptions=True)
        if preview is not None and not preview.done():
            preview.cancel()
        if core.returncode is None:
            core.terminate()
            try:
                await asyncio.wait_for(core.wait(), 20)
            except TimeoutError:
                core.kill()
                await core.wait()
        out.close()
        print("CORE-OUT", (tmp_path / "core.out").read_text(errors="replace")[-1500:])
        await endpoint.stop()
    assert False, "measurement only: fail so the log is kept"
