#!/usr/bin/env python3
"""MOR-6162 driver: walk the Hamlib (external rigctld) user path.

Runs on the Mac mini inside the synced rigplane-core checkout
(``uv run python qa/mor6162/run_scenario.py ...``). Starts a fake radio
(pty CAT fake, or Hamlib's own dummy backend), starts the real
``rigctld``, then walks the user path through RigPlane's backend and web
API, recording every step's outcome as JSON lines for TABLE.md.

Only loopback is used. Ports are chosen free at runtime (never 4532).
Everything started here is stopped by PID at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

RIGCTLD = "/opt/homebrew/bin/rigctld"
# The venv's own rigplane entry point: launched directly (no ``uv run``
# wrapper) so PID/PGID signalling reaches the real server process.
RIGPLANE_BIN = str(Path(sys.executable).parent / "rigplane")

MODELS = {
    "dummy": {"model": 1, "serial": False},
    "kenwood": {"model": 2037, "serial": True},  # TS-590SG
    "yaesu": {"model": 1036, "serial": True},  # FT-891
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Evidence:
    def __init__(self, path: Path) -> None:
        self._fh = open(path, "a", buffering=1, encoding="utf-8")

    def record(self, step: str, outcome: str, detail: object = None) -> None:
        line = {"ts": round(time.time(), 3), "step": step, "outcome": outcome}
        if detail is not None:
            line["detail"] = detail
        self._fh.write(json.dumps(line, default=str) + "\n")
        print(json.dumps(line, default=str), flush=True)


class Managed:
    def __init__(self) -> None:
        self.procs: list[subprocess.Popen] = []

    def start(self, argv: list[str], log: Path) -> subprocess.Popen:
        fh = open(log, "ab", buffering=0)
        # start_new_session: each child gets its own process group so we can
        # stop exactly the tree we started (by PGID), never a pattern kill.
        proc = subprocess.Popen(argv, stdout=fh, stderr=fh, start_new_session=True)
        self.procs.append(proc)
        return proc

    @staticmethod
    def _signal_tree(proc: subprocess.Popen, sig: int) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (OSError, ProcessLookupError):
            try:
                proc.send_signal(sig)
            except OSError:
                pass

    def stop_all(self) -> None:
        for proc in self.procs:
            self._signal_tree(proc, signal.SIGTERM)
        deadline = time.monotonic() + 10
        for proc in self.procs:
            remaining = deadline - time.monotonic()
            try:
                proc.wait(timeout=max(0.5, remaining))
            except subprocess.TimeoutExpired:
                self._signal_tree(proc, signal.SIGKILL)


def wait_tcp(port: int, timeout: float, proc: subprocess.Popen | None = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def wait_http(url: str, timeout: float, proc: subprocess.Popen | None = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def http_json(method: str, url: str, body: dict | None = None) -> tuple[int, object]:
    data = None
    headers = {"Content-Type": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8") or "null")
        except Exception:
            return exc.code, None
    except Exception as exc:
        return -1, str(exc)


def fake_control(port: int, request: dict) -> dict:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(json.dumps(request).encode("utf-8") + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8"))


# ---------------------------------------------------------------------------
# Backend-level checks (rigplane.backends.rigctld_client)
# ---------------------------------------------------------------------------


async def backend_checks(ev: Evidence, rigctld_port: int, fake_port: int | None) -> None:
    from rigplane.backends.rigctld_client.radio import RigctldClientRadio

    radio = RigctldClientRadio(host="127.0.0.1", port=rigctld_port, timeout=5.0)

    try:
        await radio.connect()
        ev.record("backend.connect", "works")
    except Exception as exc:
        ev.record("backend.connect", "broken", f"{type(exc).__name__}: {exc}")
        return

    async def check(name, coro_fn):
        try:
            result = await coro_fn()
            ev.record(name, "works", result)
            return result
        except Exception as exc:
            ev.record(name, "broken", f"{type(exc).__name__}: {exc}")
            return None

    await check("backend.get_freq", radio.get_freq)
    await check("backend.set_freq_7100000", lambda: radio.set_freq(7_100_000))
    await check("backend.get_freq_after_set", radio.get_freq)

    mode_result = await check("backend.get_mode", radio.get_mode)

    await check(
        "backend.set_mode_with_width",
        lambda: radio.set_mode("USB", filter_width=2400),
    )
    await check("backend.get_mode_after_set", radio.get_mode)

    # PTT on a fake radio only.
    await check("backend.set_ptt_on", lambda: radio.set_ptt(True))
    await check("backend.get_ptt", radio.get_ptt)
    reading = await check("backend.read_transmit_state", radio.read_transmit_state)
    await check("backend.set_ptt_off", lambda: radio.set_ptt(False))
    await check("backend.get_ptt_after_off", radio.get_ptt)

    for name in ("rf_gain", "af_level", "preamp", "attenuator_level", "nb", "nr"):
        getter = getattr(radio, f"get_{name}")
        await check(f"backend.get_{name}", getter)
    await check("backend.set_rf_gain", lambda: radio.set_rf_gain(128))
    await check("backend.get_rf_gain_after_set", radio.get_rf_gain)
    await check("backend.set_af_level", lambda: radio.set_af_level(64))
    await check("backend.set_preamp_1", lambda: radio.set_preamp(1))
    await check("backend.get_preamp_after_set", radio.get_preamp)
    await check("backend.set_attenuator_level_6", lambda: radio.set_attenuator_level(6))
    await check("backend.get_attenuator_after_set", radio.get_attenuator_level)
    await check("backend.set_nb_on", lambda: radio.set_nb(True))
    await check("backend.get_nb_after_set", radio.get_nb)
    await check("backend.set_nr_on", lambda: radio.set_nr(True))
    await check("backend.get_nr_after_set", radio.get_nr)
    await check("backend.get_vfo_slot", radio.get_vfo_slot)
    ev.record("backend.capabilities", "works", sorted(radio.capabilities))

    # Radio -> app direction: change radio-side state, read through backend.
    if fake_port is not None:
        fake_control(fake_port, {"set": {"freq_hz": 3_573_000, "mode": "3"}})
        await asyncio.sleep(0.3)
        await check("backend.radio_side_freq_change", radio.get_freq)
        await check("backend.radio_side_mode_change", radio.get_mode)
        fake_control(fake_port, {"set": {"freq_hz": 14_074_000, "mode": "2"}})

    # Radio-side state after app writes: app -> radio direction proof.
    if fake_port is not None:
        await radio.set_freq(7_055_000)
        await asyncio.sleep(0.3)
        snapshot = fake_control(fake_port, {"dump": True})
        ev.record("backend.radio_side_state_after_set_freq", "works", snapshot)
        await radio.set_freq(14_074_000)

    # Destructive last: MOR-5466 (known, fix in progress) — set_mode without
    # a width kills the session; every later command on this radio object fails.
    await check(
        "backend.set_mode_no_width (MOR-5466 known)",
        lambda: radio.set_mode("FM"),
    )
    await check(
        "backend.get_freq_after_set_mode_no_width (MOR-5466 known)",
        radio.get_freq,
    )
    try:
        await radio.connect()
        ev.record("backend.reconnect_after_mor5466", "works")
        await check("backend.get_freq_after_reconnect", radio.get_freq)
    except Exception as exc:
        ev.record("backend.reconnect_after_mor5466", "broken", f"{type(exc).__name__}: {exc}")

    try:
        await radio.disconnect()
        ev.record("backend.disconnect", "works")
    except Exception as exc:
        ev.record("backend.disconnect", "broken", f"{type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# CLI checks
# ---------------------------------------------------------------------------


def run_cli(ev: Evidence, name: str, argv: list[str], timeout: float = 60.0) -> None:
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (completed.stdout + completed.stderr).strip()[:2000]
        ev.record(
            name,
            "works" if completed.returncode == 0 else "broken",
            {"rc": completed.returncode, "output": out},
        )
    except subprocess.TimeoutExpired:
        ev.record(name, "broken", "cli timed out")


# ---------------------------------------------------------------------------
# Web checks
# ---------------------------------------------------------------------------


def _state_view(state: object) -> dict:
    if not isinstance(state, dict):
        return {"raw": state}
    main = state.get("main") if isinstance(state.get("main"), dict) else {}
    connection = state.get("connection") if isinstance(state.get("connection"), dict) else {}
    return {
        "freqHz": main.get("freqHz"),
        "mode": main.get("mode"),
        "filterWidthHz": main.get("filterWidthHz"),
        "ptt": state.get("ptt"),
        "connected": connection.get("rigConnected", state.get("connected")),
        "meter_keys": [k for k in state if "meter" in k.lower()],
        "meters": {k: state.get(k) for k in ("sMeter", "powerMeter", "swrMeter", "alcMeter")},
    }


def web_checks(ev: Evidence, web_port: int, rigctld_port: int) -> None:
    base = f"http://127.0.0.1:{web_port}"
    status, info = http_json("GET", f"{base}/api/v1/info")
    ev.record("web.get_info", "works" if status == 200 else "broken", {"status": status, "body": info})

    status, state = http_json("GET", f"{base}/api/v1/state")
    ev.record(
        "web.get_state",
        "works" if status == 200 else "broken",
        {"status": status, **_state_view(state)},
    )

    status, caps = http_json("GET", f"{base}/api/v1/capabilities")
    ev.record("web.get_capabilities", "works" if status == 200 else "broken", {"status": status, "body": caps})

    # Connect (operator path)
    status, body = http_json("POST", f"{base}/api/v1/radio/connect", {})
    ev.record("web.radio_connect", "works" if status in (200, 201, 204) else "broken", {"status": status, "body": body})

    # Web -> radio: set freq
    status, body = http_json(
        "POST",
        f"{base}/api/v1/commands",
        {"name": "set_freq", "params": {"freq": 7_200_000}},
    )
    ev.record("web.set_freq", "works" if status == 200 else "broken", {"status": status, "body": body})
    time.sleep(4.0)
    status, state = http_json("GET", f"{base}/api/v1/state")
    view = _state_view(state)
    ev.record(
        "web.state_freq_after_set",
        "works" if view.get("freqHz") == 7_200_000 else "broken",
        {"status": status, **view},
    )

    # PTT through the managed-transmit document (the app's TX path).
    status, doc = http_json("GET", f"{base}/api/v1/managed-transmit")
    ev.record("web.managed_transmit_doc", "works" if status == 200 else "broken", {"status": status, "body": doc})
    status, body = http_json(
        "POST", f"{base}/api/v1/managed-transmit/command", {"operation": "transmit_on"}
    )
    ev.record("web.ptt_on (managed-transmit)", "works" if status in (200, 202) else "broken", {"status": status, "body": body})
    time.sleep(4.0)
    status, state = http_json("GET", f"{base}/api/v1/state")
    view = _state_view(state)
    ev.record("web.state_ptt_after_on", "works" if view.get("ptt") is True else "broken", {"status": status, **view})
    status, body = http_json(
        "POST", f"{base}/api/v1/managed-transmit/command", {"operation": "force_off"}
    )
    ev.record("web.ptt_off (managed-transmit)", "works" if status in (200, 202) else "broken", {"status": status, "body": body})
    time.sleep(4.0)
    status, state = http_json("GET", f"{base}/api/v1/state")
    view = _state_view(state)
    ev.record("web.state_ptt_after_off", "works" if view.get("ptt") is False else "broken", {"status": status, **view})

    # Levels through the web API
    for cmd, params in (
        ("set_rf_gain", {"level": 128}),
        ("set_af_level", {"level": 64}),
        ("set_preamp", {"level": 1}),
        ("set_attenuator", {"db": 6}),
        ("set_nb", {"on": True}),
        ("set_nr", {"on": True}),
    ):
        status, body = http_json("POST", f"{base}/api/v1/commands", {"name": cmd, "params": params})
        ev.record(f"web.{cmd}", "works" if status == 200 else "broken", {"status": status, "body": body})

    # Unsupported-for-this-backend commands: is the user told why?
    for cmd, params in (
        ("set_rf_power", {"level": 50}),
        ("set_data_mode", {"on": True}),
        ("set_agc", {"on": True}),
        ("set_tuner_status", {"value": 1}),
    ):
        status, body = http_json("POST", f"{base}/api/v1/commands", {"name": cmd, "params": params})
        ev.record(f"web.unsupported.{cmd}", "works" if status != 200 else "works(expected-refusal)", {"status": status, "body": body})

    # Destructive last: set mode the way the UI sends it (no filter) — MOR-5466.
    status, body = http_json(
        "POST",
        f"{base}/api/v1/commands",
        {"name": "set_mode", "params": {"mode": "USB"}},
    )
    ev.record("web.set_mode_no_filter (MOR-5466 known)", "works" if status == 200 else "broken", {"status": status, "body": body})
    time.sleep(6.0)
    status, state = http_json("GET", f"{base}/api/v1/state")
    ev.record(
        "web.state_after_mode_no_filter (MOR-5466 known)",
        "works" if status == 200 else "broken",
        {"status": status, **_state_view(state)},
    )
    # set_mode with a filter number (UI filter-preset flow).
    status, body = http_json(
        "POST",
        f"{base}/api/v1/commands",
        {"name": "set_mode", "params": {"mode": "USB", "filter": 1}},
    )
    ev.record("web.set_mode_with_filter_num", "works" if status == 200 else "broken", {"status": status, "body": body})
    time.sleep(5.0)
    status, state = http_json("GET", f"{base}/api/v1/state")
    ev.record(
        "web.state_after_mode_with_filter_num",
        "works" if status == 200 else "broken",
        {"status": status, **_state_view(state)},
    )

    # Radio -> app direction is covered by state polling above; final state.
    time.sleep(4.0)
    status, state = http_json("GET", f"{base}/api/v1/state")
    ev.record(
        "web.final_state",
        "works" if status == 200 else "broken",
        {"status": status, **_state_view(state)},
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dialect", choices=sorted(MODELS), required=True)
    parser.add_argument("--out", required=True, help="output directory for logs")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--skip-web", action="store_true")
    parser.add_argument("--skip-backend", action="store_true")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ev = Evidence(out / "evidence.jsonl")
    managed = Managed()

    rigctld_port = free_port()
    web_port = free_port()
    model = MODELS[args.dialect]["model"]
    fake_port = None
    fake_ready = out / "fake_ready.json"

    try:
        # 1. fake radio (pty) for real-model dialects
        if MODELS[args.dialect]["serial"]:
            fake = managed.start(
                [
                    args.python,
                    str(Path(__file__).parent / "fake_radio.py"),
                    "--dialect",
                    args.dialect,
                    "--link",
                    str(out / "fake_serial"),
                    "--log",
                    str(out / "cat_exchange.jsonl"),
                    "--ready",
                    str(fake_ready),
                ],
                out / "fake_radio.log",
            )
            deadline = time.monotonic() + 15
            while not fake_ready.exists():
                if fake.poll() is not None or time.monotonic() > deadline:
                    ev.record("fake.start", "broken", "fake radio did not start")
                    return 1
                time.sleep(0.2)
            ready = json.loads(fake_ready.read_text())
            fake_port = ready["control_port"]
            ev.record("fake.start", "works", {"dialect": args.dialect})

        # 2. rigctld (real Hamlib) with explicit free port, loopback only
        rigctld_argv = [RIGCTLD, "-m", str(model), "-T", "127.0.0.1", "-t", str(rigctld_port), "-vvvvv"]
        if MODELS[args.dialect]["serial"]:
            rigctld_argv += ["-r", str(out / "fake_serial")]
        rigctld = managed.start(rigctld_argv, out / "rigctld.log")
        if not wait_tcp(rigctld_port, 30, proc=rigctld):
            ev.record("rigctld.start", "broken", f"rigctld -m {model} did not open its port")
            return 1
        ev.record("rigctld.start", "works", {"model": model})

        # 3. read-only probe ("check without transmitting")
        if not args.skip_backend:
            from rigplane.backends.hamlib_models import (
                load_hamlib_model_catalog,
                parse_hamlib_model_list,
            )
            from rigplane.backends.hamlib_probe import (
                HamlibProbeTarget,
                ProbeOptions,
                probe_hamlib_rigctld_targets,
            )

            catalog = load_hamlib_model_catalog(tools=(RIGCTLD,))
            ev.record(
                "probe.model_catalog",
                "works" if catalog.models else "broken",
                {
                    "models": len(catalog.models),
                    "degraded": catalog.degraded_reason,
                    "sample": [
                        f"{m.model_id}:{m.name}"
                        for m in list(catalog.models.values())[:5]
                    ],
                },
            )
            # MOR-6129 known: parse real `rigctld -l` output
            completed = subprocess.run(
                [RIGCTLD, "-l"], capture_output=True, text=True, timeout=15
            )
            parsed = parse_hamlib_model_list(completed.stdout)
            ev.record(
                "probe.parse_model_list (MOR-6129 known)",
                "works" if len(parsed) > 100 else "broken",
                {"parsed_models": len(parsed), "first_lines": completed.stdout.splitlines()[:4]},
            )

            probe_results = asyncio.run(
                probe_hamlib_rigctld_targets(
                    [HamlibProbeTarget("127.0.0.1", rigctld_port, model_id=model)],
                    options=ProbeOptions(enabled=True, command_timeout=2.0, target_timeout=10.0),
                    catalog=catalog,
                )
            )
            ev.record(
                "probe.read_only_validate",
                "works",
                [
                    {
                        "target": r.target_ref,
                        "candidates": [
                            {"model": c.suggested_model, "confidence": c.confidence, "next": c.safe_next_action}
                            for c in r.candidates
                        ],
                        "audit": [
                            {"op": a.operation, "status": a.status} for a in r.audit
                        ],
                    }
                    for r in probe_results
                ],
            )

            # 4. backend-level path
            asyncio.run(backend_checks(ev, rigctld_port, fake_port))

            # 5. CLI path
            cli_base = [
                RIGPLANE_BIN,
                "--backend", "rigctld",
                "--host", "127.0.0.1",
                "--control-port", str(rigctld_port),
            ]
            run_cli(ev, "cli.status", cli_base + ["status"])
            run_cli(ev, "cli.freq_get", cli_base + ["freq"])
            run_cli(ev, "cli.meter", cli_base + ["meter"])
            run_cli(ev, "cli.mode_set_no_width (MOR-5466 known)", cli_base + ["mode", "USB"])
            run_cli(ev, "cli.status_after_mode_set", cli_base + ["status"])
            run_cli(ev, "cli.power (no power control)", cli_base + ["power"])
            run_cli(ev, "cli.discover_validate", [
                RIGPLANE_BIN, "discover",
                "--hamlib-validate",
                "--rigctld-host", "127.0.0.1",
                "--rigctld-port", str(rigctld_port),
            ])

        if not args.skip_web:
            # 6. web path
            web = managed.start(
                [
                    RIGPLANE_BIN,
                    "--backend", "rigctld",
                    "--host", "127.0.0.1",
                    "--control-port", str(rigctld_port),
                    "web",
                    "--listen", "127.0.0.1",
                    "--port", str(web_port),
                    "--no-rigctld",
                ],
                out / "web.log",
            )
            if not wait_http(f"http://127.0.0.1:{web_port}/api/v1/info", 120, proc=web):
                ev.record("web.start", "broken", "web server did not come up")
            else:
                ev.record("web.start", "works")
                web_checks(ev, web_port, rigctld_port)

                # 7. rigctld goes away and comes back
                Managed._signal_tree(rigctld, signal.SIGTERM)
                rigctld.wait(timeout=15)
                ev.record("failover.rigctld_killed", "works")
                time.sleep(8)
                status, state = http_json("GET", f"http://127.0.0.1:{web_port}/api/v1/state")
                ev.record(
                    "failover.state_during_outage",
                    "works" if status == 200 else "broken",
                    {"status": status, **_state_view(state)},
                )
                rigctld2 = managed.start(rigctld_argv, out / "rigctld2.log")
                if wait_tcp(rigctld_port, 30, proc=rigctld2):
                    ev.record("failover.rigctld_restarted", "works")
                    time.sleep(12)
                    status, state = http_json("GET", f"http://127.0.0.1:{web_port}/api/v1/state")
                    view = _state_view(state)
                    ev.record(
                        "failover.state_after_return",
                        "works" if isinstance(view.get("freqHz"), int) and view["freqHz"] > 0 else "broken",
                        {"status": status, **view},
                    )
                else:
                    ev.record("failover.rigctld_restarted", "broken", "rigctld did not restart")

                # 8. crash while keyed: key up, SIGKILL the web process,
                # restart it, see whether the keyed radio is released (MOR-4192).
                # First: does the operator disconnect/connect workaround
                # restore TX after the rigctld restart above?
                http_json("POST", f"http://127.0.0.1:{web_port}/api/v1/radio/disconnect", {})
                time.sleep(3)
                http_json("POST", f"http://127.0.0.1:{web_port}/api/v1/radio/connect", {})
                time.sleep(8)
                wstatus, wbody = http_json(
                    "POST", f"http://127.0.0.1:{web_port}/api/v1/managed-transmit/command",
                    {"operation": "transmit_on"})
                ev.record(
                    "failover.tx_after_operator_reconnect",
                    "works" if wstatus in (200, 202) else "broken",
                    {"status": wstatus, "body": wbody},
                )
                http_json("POST", f"http://127.0.0.1:{web_port}/api/v1/managed-transmit/command",
                          {"operation": "force_off"})
                time.sleep(3)
                cstatus, cbody = http_json(
                    "POST", f"http://127.0.0.1:{web_port}/api/v1/managed-transmit/command",
                    {"operation": "transmit_on"})
                ev.record(
                    "crash.transmit_on_reply",
                    "works" if cstatus in (200, 202) else "broken",
                    {"status": cstatus, "body": cbody},
                )
                time.sleep(3)
                status, state = http_json("GET", f"http://127.0.0.1:{web_port}/api/v1/state")
                ev.record("crash.state_keyed_before_kill", "works", _state_view(state))
                Managed._signal_tree(web, signal.SIGKILL)
                web.wait(timeout=15)
                ev.record("crash.web_killed_while_keyed", "works")
                if fake_port is not None:
                    snapshot = fake_control(fake_port, {"dump": True})
                    ev.record("crash.radio_still_keyed", "works", {"ptt": snapshot.get("ptt")})
                web2 = managed.start(
                    [
                        RIGPLANE_BIN,
                        "--backend", "rigctld",
                        "--host", "127.0.0.1",
                        "--control-port", str(rigctld_port),
                        "web",
                        "--listen", "127.0.0.1",
                        "--port", str(web_port),
                        "--no-rigctld",
                    ],
                    out / "web2.log",
                )
                if wait_http(f"http://127.0.0.1:{web_port}/api/v1/info", 120, proc=web2):
                    ev.record("crash.web_restarted", "works")
                    time.sleep(8)
                    status, state = http_json("GET", f"http://127.0.0.1:{web_port}/api/v1/state")
                    view = _state_view(state)
                    ev.record(
                        "crash.ptt_after_restart (MOR-4192 known)",
                        "works",
                        {"status": status, **view},
                    )
                    if fake_port is not None:
                        snapshot = fake_control(fake_port, {"dump": True})
                        ev.record("crash.radio_keyed_after_restart (MOR-4192 known)", "works", {"ptt": snapshot.get("ptt")})
                    status, doc = http_json("GET", f"http://127.0.0.1:{web_port}/api/v1/managed-transmit")
                    ev.record("crash.managed_transmit_doc_after_restart (MOR-4192 known)", "works", {"status": status, "body": doc})
                    # leave it safe: unkey
                    http_json("POST", f"http://127.0.0.1:{web_port}/api/v1/managed-transmit/command",
                              {"operation": "force_off"})
                    time.sleep(3)
                    if fake_port is not None:
                        snapshot = fake_control(fake_port, {"dump": True})
                        ev.record("crash.radio_unkeyed_after_manual_off", "works", {"ptt": snapshot.get("ptt")})
                else:
                    ev.record("crash.web_restarted", "broken", "web did not restart")

        ev.record("scenario.complete", "works")
        return 0
    finally:
        managed.stop_all()
        try:
            (out / "fake_serial").unlink()
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    sys.exit(main())
