#!/usr/bin/env python3
"""RX rows for the Core radio smoke. RECEIVE ONLY.

Ported from the bench probe (MOR-5313): the bench copy lived outside any
repository, so this file is the version later release candidates run — point
the session runner's PROBE at it, or invoke it directly. Self-contained
(stdlib + aiohttp): it never imports the rigplane package under test.

Only five commands can ever leave this process, each through `command()`, which refuses any
other name: set_af_level, set_filter_width, set_preamp, set_freq, set_mode.

MOR-5313: the audio_run row FAILs when the client received no audio frames,
however clean the server-side samples look (a 300 s rc3 LAN run that
delivered 0 frames was marked PASS).

usage:
  rx_rows.py --base URL --radio NAME --out DIR --rows LIST --expect-version V [--rigctld PORT]
             [--fm-scope-freq HZ] [--audio-run SECONDS] [--client-id ID]
rows: info connect af state width preamp smeter rigctld scope audio fm_scope audio_run
The dial (after fm_scope) and the AF gain are always restored with readback in `finally`.
Every row appends one line to <out>/rows.jsonl: {"row", "verdict": PASS|FAIL|NA, "detail", ...}.
Exit code: 0 when every requested and automatic row is PASS, 4 when any is not, 2 on a transport/probe error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.request
from array import array
from datetime import datetime, timezone

# command name -> (param key, state path read back)
ALLOWED = {
    "set_af_level": ("level", "main.afLevel"),
    "set_filter_width": ("width", "main.filterWidth"),
    "set_preamp": ("level", "main.preamp"),
    "set_freq": ("freq", "main.freqHz"),
    "set_mode": ("mode", "main.mode"),
}
RECEIVER_COMMANDS = ("set_af_level", "set_filter_width", "set_preamp")
TX_WORDS = ("ptt", "transmit", "tx_", "_tx", "tune", "keyer", "send_cw", "cw_text", "power", "tuner")
STRUCTURE_MIN_SPREAD = 8  # of 0..255: a frame whose max-min is below this is flat
INTERESTING = re.compile(r"reopen|restart|recover|watchdog|silent|gap|dropout|discontinu|overrun|underrun", re.I)
# MOR-5313: an audio_run row is PASS only if the client actually received
# frames — the rc3 LAN run delivered 0 frames in 300 s and was marked PASS.
AUDIO_RUN_MIN_FRAMES = 1


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def pick(document, path: str):
    current = document
    for key in path.split("."):
        if isinstance(current, dict):
            current = current.get(key)
        else:
            return None
    return current


def find_values(node, wanted: str, path: str = "") -> list[str]:
    """Paths whose scalar value equals `wanted` (string compare, case-insensitive)."""
    hits = []
    if isinstance(node, dict):
        for key, value in node.items():
            hits += find_values(value, wanted, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            hits += find_values(value, wanted, f"{path}[{index}]")
    elif node is not None and str(node).lower() == wanted.lower():
        hits.append(path)
    return hits


def interesting_numbers(node, path: str = "", out: dict | None = None) -> dict:
    """Scalar leaves whose path mentions silence, reopens, restarts or dropouts (schema-agnostic)."""
    if out is None:
        out = {}
    if isinstance(node, dict):
        for key, value in node.items():
            interesting_numbers(value, f"{path}.{key}" if path else key, out)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, (dict, list)):
                interesting_numbers(value, f"{path}[{index}]", out)
    elif path and INTERESTING.search(path) and isinstance(node, (int, float, bool, str)):
        out[path] = node
    return out


def parse_frame(data: bytes) -> dict:
    """The v2 scope frame (frontend/src/lib/runtime/scope-frame.ts), read with struct."""
    if len(data) < 56:
        raise ValueError("short header")
    mtype, source, flags, id_len, receiver, width, epoch, seq = struct.unpack_from("<BBBBHHII", data, 0)
    if mtype != 2:
        raise ValueError("message type")
    pixel_offset = 56 + id_len
    has_pixels = bool(flags & 2)
    if width == 0 or len(data) != pixel_offset + (width if has_pixels else 0):
        raise ValueError("pixel length")
    return {
        "source_id": data[56:pixel_offset].decode("ascii"),
        "receiver": None if receiver == 65535 else receiver,
        "width": width,
        "epoch": epoch,
        "seq": seq,
        "out_of_range": bool(flags & 1),
        "pixels": data[pixel_offset : pixel_offset + width] if has_pixels else None,
    }


def dbfs_of(pcm: bytes) -> float | None:
    samples = array("h")
    count = len(pcm) // 2
    if count == 0:
        return None
    samples.frombytes(pcm[: count * 2])
    rms = math.sqrt(sum(s * s for s in samples) / count)
    return round(20 * math.log10(rms / 32768.0), 1) if rms else -120.0


class Probe:
    def __init__(self, args):
        self.args = args
        self.base = args.base.rstrip("/")
        self.radio = args.radio
        self.out = args.out.rstrip("/")
        self.rows_path = f"{self.out}/rows.jsonl"
        self.client_id = args.client_id
        self.results: dict[str, str] = {}
        self.ptt_true = 0
        self.original = None
        self.af_changed = False
        self.moved_from = None  # (mode, freq) once a tune row moved the dial

    # ---- plumbing ------------------------------------------------------------------------------------
    def row(self, name: str, verdict: str, detail, **extra) -> str:
        record = {"at_utc": now_iso(), "row": name, "verdict": verdict, "detail": detail, **extra}
        with open(self.rows_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")
        self.results[name] = verdict
        print(f"{verdict:4s} {name}: {json.dumps(detail, default=str)[:700]}", flush=True)
        return verdict

    def save(self, name: str, document) -> None:
        with open(f"{self.out}/{name}", "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=1, default=str)

    def load(self, name: str):
        with open(f"{self.out}/{name}", encoding="utf-8") as handle:
            return json.load(handle)

    def exists(self, name: str) -> bool:
        return os.path.exists(f"{self.out}/{name}")

    def get(self, path: str, timeout: float = 8):
        with urllib.request.urlopen(self.base + path, timeout=timeout) as response:
            return json.load(response)

    def state(self):
        document = self.get("/api/v1/state")
        if isinstance(document, dict) and isinstance(document.get("data"), dict) and "main" in document["data"]:
            return document["data"]  # a WS-style envelope nests the state under "data"
        return document

    def command(self, name: str, params: dict):
        if name not in ALLOWED or any(word in name.lower() for word in TX_WORDS):
            sys.exit(f"refused: '{name}' is not an RX-only command this probe may send")
        body = json.dumps({"name": name, "params": params}).encode()
        request = urllib.request.Request(
            self.base + "/api/v1/commands", data=body, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")[:400]
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    def facts(self, state: dict) -> dict:
        main = state.get("main") or {}
        connection = state.get("connection") or {}
        if state.get("ptt") is True:
            self.ptt_true += 1
        return {
            "freqHz": main.get("freqHz"),
            "mode": main.get("mode"),
            "filter": main.get("filter"),
            "filterWidth": main.get("filterWidth"),
            "preamp": main.get("preamp"),
            "att": main.get("att"),
            "afLevel": main.get("afLevel"),
            "squelch": main.get("squelch"),
            "sMeter": main.get("sMeter"),
            "powerLevel": state.get("powerLevel"),
            "ptt": state.get("ptt"),
            "split": state.get("split"),
            "powerOn": state.get("powerOn"),
            "rigConnected": connection.get("rigConnected"),
            "radioReady": connection.get("radioReady"),
        }

    @staticmethod
    def strictly_seen(state: dict, path: str) -> bool:
        status = (state.get("fieldStatus") or {}).get(path) or {}
        return (
            status.get("observed") is True
            and status.get("freshness") in ("fresh", "stale")
            and status.get("availability") in ("available", "stale")
        )

    @staticmethod
    def _equal(got, value) -> bool:
        if isinstance(value, float) and isinstance(got, (int, float)) and not isinstance(got, bool):
            return math.isclose(float(got), value, abs_tol=1e-9)
        return got == value

    def write(self, name: str, value, settle: float = 8.0) -> dict:
        """One allow-listed write with readback; `match` needs an accepted command and equal readback."""
        key, path = ALLOWED[name]
        params = {key: value}
        if name in RECEIVER_COMMANDS:
            params["receiver"] = 0
        before = pick(self.state(), path)
        sent = now_iso()
        code, reply = self.command(name, params)
        accepted = code == 200 and isinstance(reply, dict) and reply.get("ok") is True
        started = time.monotonic()
        got = None
        while time.monotonic() - started < settle:
            got = pick(self.state(), path)
            if self._equal(got, value):
                break
            time.sleep(0.1)
        return {
            "at_utc": sent,
            "command": name,
            "params": params,
            "path": path,
            "before": before,
            "http": code,
            "reply": reply,
            "readback": got,
            "after_s": round(time.monotonic() - started, 2),
            "accepted": accepted,
            "match": accepted and self._equal(got, value),
        }

    def caps(self) -> dict:
        if self.exists("caps.json"):
            return self.load("caps.json")
        caps = self.get("/api/v1/capabilities", timeout=15)
        self.save("caps.json", caps)
        return caps

    @staticmethod
    def source_ids(caps: dict) -> list[str]:
        return [s.get("id") if isinstance(s, dict) else str(s) for s in (caps.get("scopeSources") or [])]

    def ui_span(self) -> float:
        """audioScopePassbandView: full 48 kHz when no width is seen, else 1.25x the drawn width."""
        state = self.state()
        width = pick(state, "main.filterWidth")
        if not self.strictly_seen(state, "main.filterWidth") or not isinstance(width, (int, float)) or width <= 0:
            return 48000.0
        return float(math.ceil(min(width, 24000) * 1.25))

    def _level(self, runtime: dict):
        for candidate in (pick(runtime, "bridge.stats.rx_level_dbfs"), pick(runtime, "bridge.rx_level_dbfs"),
                          pick(runtime, "audioSession.rx_level_dbfs")):
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                return candidate
        hits = []

        def walk(node, path=""):
            if isinstance(node, dict):
                for key, value in node.items():
                    walk(value, f"{path}.{key}" if path else key)
            elif isinstance(node, list):
                for index, value in enumerate(node[:4]):
                    walk(value, f"{path}[{index}]")
            elif isinstance(node, (int, float)) and not isinstance(node, bool) and re.search(r"level.*db|dbfs", path, re.I):
                hits.append(node)

        walk(runtime)
        return hits[0] if hits else None

    def wait_http(self, timeout: float) -> None:
        """Block until GET /api/v1/info answers (the listener is up); re-raise the last error after `timeout`."""
        started = time.monotonic()
        while True:
            try:
                self.get("/api/v1/info", timeout=4)
                return
            except urllib.error.HTTPError:
                return  # listening: an unexpected status is for the info row to judge
            except (urllib.error.URLError, OSError):
                if time.monotonic() - started >= timeout:
                    raise
                time.sleep(0.5)

    # ---- rows ----------------------------------------------------------------------------------------
    def row_info(self) -> str:
        info = self.get("/api/v1/info")
        self.save("info.json", {"at_utc": now_iso(), "info": info})
        version_paths = find_values(info, self.args.expect_version)
        model_paths = find_values(info, self.radio)
        detail = {
            "server_version_paths": version_paths[:4],
            "model_paths": model_paths[:4],
            "top_keys": sorted(info)[:40] if isinstance(info, dict) else str(type(info)),
        }
        ok = bool(version_paths) and bool(model_paths)
        return self.row("info", "PASS" if ok else "FAIL", detail)

    def row_connect(self) -> str:
        started = time.monotonic()
        state = {}
        while time.monotonic() - started < self.args.connect_timeout:
            try:
                state = self.state()
            except (urllib.error.URLError, OSError, ValueError):
                state = {}
            facts = self.facts(state)
            if self._connected(facts):
                break
            time.sleep(0.5)
        facts = self.facts(state)
        waited = round(time.monotonic() - started, 2)
        self.original = facts
        self.save("state-original.json", {"at_utc": now_iso(), "facts": facts, "state": state})
        return self.row("connect", "PASS" if self._connected(facts) else "FAIL", {"waited_s": waited, **facts})

    @staticmethod
    def _connected(facts: dict) -> bool:
        return bool(
            facts["rigConnected"] and facts["radioReady"]
            and isinstance(facts["freqHz"], int) and facts["freqHz"] > 0 and facts["mode"]
        )

    def row_af(self) -> str:
        assert self.original is not None, "connect row first"
        record = self.write("set_af_level", 0.0, settle=10.0)
        self.af_changed = True
        self.save("af0.json", record)
        return self.row("af", "PASS" if record["match"] else "FAIL", record)

    def row_state(self) -> str:
        state = self.state()
        facts = self.facts(state)
        self.save("state-rows.json", {"at_utc": now_iso(), "facts": facts, "state": state})
        ok = facts["freqHz"] is not None and facts["mode"] is not None and facts["ptt"] is False
        return self.row("state", "PASS" if ok else "FAIL", facts)

    def row_width(self) -> str:
        caps = self.caps()
        supported = "filter_width" in (caps.get("capabilities") or [])  # capability tags, not command names
        state = self.state()
        seen = self.strictly_seen(state, "main.filterWidth")
        base = pick(state, "main.filterWidth")
        if not supported or not seen or not isinstance(base, int):
            return self.row("width", "NA", {
                "reason": "filter_width capability not offered" if not supported else "main.filterWidth not observed/available in this mode (fixed width)",
                "supported": supported,
                "strictly_seen": seen,
                "filterWidth": base,
                "mode": pick(state, "main.mode"),
                "fieldStatus": (state.get("fieldStatus") or {}).get("main.filterWidth"),
            })
        mode = pick(state, "main.mode")
        config = (caps.get("filterConfig") or {}).get(mode) if isinstance(caps.get("filterConfig"), dict) else None
        if config is not None and config.get("fixed") is True:
            return self.row("width", "NA", {"reason": "filter width fixed in %s (profile filters.width.%s.fixed)" % (mode, mode),
                                             "mode": mode, "filterWidth": base, "filterConfig": config})
        if config is not None and config.get("table"):  # the radio's own width table: the two values nearest the current one
            values = sorted((v for v in config["table"] if v != base), key=lambda v: (abs(v - base), v))[:2]
        else:  # round values below the current one, as the 3.5.0rc1 receipt did (2400/1800 from 3000)
            table = ((3000, (2400, 1800)), (2400, (2000, 1500)), (1800, (1500, 1000)), (1000, (900, 600)), (600, (500, 300)))
            values = list(next((pair for floor, pair in table if base >= floor), (base + 200, base + 400)))
            if config is not None and config.get("segments"):  # keep only values the profile's segments can represent
                segments = config["segments"]
                values = [v for v in values if any(s["hzMin"] <= v <= s["hzMax"] and (v - s["hzMin"]) % s["stepHz"] == 0 for s in segments)]
        values = [v for v in values if v != base and v > 0][:2]
        attempts = [self.write("set_filter_width", v) for v in values]
        restore = self.write("set_filter_width", base, settle=12.0)
        self.save("width.json", {"base": base, "attempts": attempts, "restore": restore})
        ok = bool(values) and all(a["match"] for a in attempts) and restore["match"]
        return self.row("width", "PASS" if ok else "FAIL", {
            "mode": mode,
            "base": base,
            "written": [{"value": a["params"]["width"], "readback": a["readback"], "http": a["http"],
                         "after_s": a["after_s"], "match": a["match"], "reply": None if a["match"] else a["reply"]}
                        for a in attempts],
            "restore": {"value": base, "readback": restore["readback"], "after_s": restore["after_s"], "match": restore["match"]},
        })

    def row_preamp(self) -> str:
        caps = self.caps()
        supported = "preamp" in (caps.get("capabilities") or [])  # capability tags, not command names
        state = self.state()
        base = pick(state, "main.preamp")
        if not supported or not isinstance(base, int) or not self.strictly_seen(state, "main.preamp"):
            return self.row("preamp", "NA", {"reason": "preamp capability not offered" if not supported else "main.preamp not observed/available",
                                             "supported": supported, "preamp": base,
                                             "fieldStatus": (state.get("fieldStatus") or {}).get("main.preamp")})
        order = [1, 2, 0] if base == 0 else ([0, 2, 1] if base == 1 else [0, 1, 2])
        attempts, matched = [], []
        for value in order[:2]:
            record = self.write("set_preamp", value, settle=8.0)
            attempts.append(record)
            if record["match"]:
                matched.append(value)
        restore = self.write("set_preamp", base, settle=10.0)
        self.save("preamp.json", {"base": base, "attempts": attempts, "restore": restore})
        ok = bool(matched) and restore["match"]
        return self.row("preamp", "PASS" if ok else "FAIL", {
            "freqHz": pick(state, "main.freqHz"),
            "base": base,
            "written": [{"value": a["params"]["level"], "readback": a["readback"], "http": a["http"],
                         "after_s": a["after_s"], "match": a["match"], "reply": None if a["match"] else a["reply"]}
                        for a in attempts],
            "restore": {"value": base, "readback": restore["readback"], "after_s": restore["after_s"], "match": restore["match"]},
        })

    def row_smeter(self) -> str:
        seconds, every = 12.0, 0.4
        values, failed, none = [], 0, 0
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                value = pick(self.state(), "main.sMeter")
                if value is None:
                    none += 1
                else:
                    values.append(value)
            except Exception:
                failed += 1
            time.sleep(every)
        self.save("smeter.json", {"values": values, "failed": failed, "none": none})
        ok = failed == 0 and none == 0 and len(values) >= 20
        return self.row("smeter", "PASS" if ok else "FAIL", {
            "samples": len(values), "failed": failed, "none": none, "distinct": len(set(values)),
            "min": min(values) if values else None, "max": max(values) if values else None,
        })

    def row_rigctld(self) -> str:
        port = self.args.rigctld
        if not port:
            return self.row("rigctld", "NA", {"reason": "no rigctld port given"})

        def rig(cmd: str) -> str:
            with socket.create_connection(("127.0.0.1", port), timeout=4) as connection:
                connection.sendall((cmd + "\n").encode())
                connection.settimeout(2)
                data = b""
                try:
                    while True:
                        chunk = connection.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                        if data.count(b"\n") >= (2 if cmd in ("m", "s", "i", "x") else 1):
                            break
                except socket.timeout:
                    pass
            return data.decode(errors="replace").strip()

        answers = {cmd: rig(cmd) for cmd in ("f", "m", "s", "i", "x", "t")}
        self.save("rigctld.json", answers)
        ok = all(a and not a.startswith(("ERROR", "RPRT -")) for a in answers.values())
        return self.row("rigctld", "PASS" if ok else "FAIL", {"port": port, **answers})

    async def _scope(self, source_id: str, seconds: float, span: float, receiver, width: int = 1024, fps: float = 10.0) -> dict:
        import aiohttp

        request = {"type": "subscribe", "sourceId": source_id, "receiver": receiver, "view": {"follow": "vfo", "spanHz": span},
                   "width": width, "maxFps": fps, "requestSeq": 1}
        texts, frames, others, close_info = [], [], [], None
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=seconds + 20)
        opened = time.monotonic()
        deadline = None
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.ws_connect(self.base + "/api/v1/scope", max_msg_size=8 * 1024 * 1024) as ws:
                await ws.send_str(json.dumps(request))
                while True:
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        break
                    wait = seconds + 15 if remaining is None else min(remaining + 0.5, seconds + 15)
                    try:
                        message = await ws.receive(timeout=wait)
                    except asyncio.TimeoutError:
                        break
                    at = round(time.monotonic() - opened, 3)
                    if message.type == aiohttp.WSMsgType.TEXT:
                        document = json.loads(message.data)
                        texts.append({"t_s": at, "doc": document})
                        if document.get("type") == "granted":
                            if deadline is None:
                                deadline = time.monotonic() + seconds
                        elif document.get("type") == "error":
                            break  # a refusal: nothing else follows on this stream
                    elif message.type == aiohttp.WSMsgType.BINARY:
                        try:
                            frame = parse_frame(message.data)
                        except Exception as exc:
                            others.append({"t_s": at, "decode_error": repr(exc), "len": len(message.data)})
                            continue
                        if frame["source_id"] != source_id:
                            others.append({"t_s": at, "source": frame["source_id"]})
                            continue
                        if deadline is None:
                            deadline = time.monotonic() + seconds
                        pixels = frame["pixels"]
                        record = {"t_s": at, "seq": frame["seq"], "width": frame["width"], "bins": 0 if pixels is None else len(pixels),
                                  "out_of_range": frame["out_of_range"]}
                        if pixels:
                            record.update(min=min(pixels), max=max(pixels), mean=round(sum(pixels) / len(pixels), 2))
                        frames.append(record)
                    elif message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                        close_info = {"t_s": at, "type": "CLOSE", "code": ws.close_code}
                        break
                    elif message.type == aiohttp.WSMsgType.ERROR:
                        close_info = {"t_s": at, "type": "ERROR", "exception": repr(ws.exception())}
                        break
                try:
                    await ws.send_str('{"type":"unsubscribe"}')
                except Exception:
                    pass
        grants = [t["doc"] for t in texts if t["doc"].get("type") == "granted"]
        errors = [t["doc"] for t in texts if t["doc"].get("type") == "error"]
        lows = [f["min"] for f in frames if "min" in f]
        highs = [f["max"] for f in frames if "max" in f]
        spread = (max(highs) - min(lows)) if lows else 0
        return {
            "request": request,
            "measured_s": round(time.monotonic() - opened, 2),
            "grant": "granted" if grants else ("refused" if errors else "none"),
            "grants": len(grants),
            "errors": errors[:3],
            "settled_grant": grants[-1] if grants else None,
            "frames": len(frames),
            "frames_with_bins": len(lows),
            "frame_widths": sorted({f["width"] for f in frames}),
            "bin_counts": sorted({f["bins"] for f in frames}),
            "seq_range": [frames[0]["seq"], frames[-1]["seq"]] if frames else None,
            "first_frame_latency_s": frames[0]["t_s"] if frames else None,
            "frames_with_structure": sum(1 for f in frames if f.get("max", 0) - f.get("min", 0) >= STRUCTURE_MIN_SPREAD),
            "pixel_min": min(lows) if lows else None,
            "pixel_max": max(highs) if highs else None,
            "data_present": bool(lows) and spread >= STRUCTURE_MIN_SPREAD,
            "texts": texts,
            "frame_records": frames,
            "other_messages": others[:5],
            "close": close_info,
        }

    @staticmethod
    def _scope_summary(result: dict) -> dict:
        keys = ("grant", "grants", "errors", "frames", "frames_with_bins", "frames_with_structure", "bin_counts",
                "pixel_min", "pixel_max", "data_present", "first_frame_latency_s", "measured_s", "close")
        return {key: result.get(key) for key in keys}

    def row_scope(self) -> str:
        caps = self.caps()
        ids = self.source_ids(caps)
        default = caps.get("scopeDefaultSourceId")
        results = {}
        rf_sources = [s for s in ids if s != "audio_fft"]
        if rf_sources:  # a radio (RF) source: 5 s at 10 fps, as the 3.5.0rc1 receipt did
            for source in rf_sources[:2]:
                results[source] = asyncio.run(self._scope(source, 5.0, 25000.0, 0 if source == "radio" else None))
        elif "audio_fft" in ids:  # only an audio FFT exists: 5 s with the web UI's view
            results["audio_fft"] = asyncio.run(self._scope("audio_fft", 5.0, self.ui_span(), None, 1024, 20.0))
        self.save("scope.json", {"sources": ids, "default": default, "results": results})
        ok = any(v["grant"] == "granted" and v["frames"] >= 5 and v["frames_with_bins"] >= 5 for v in results.values())
        return self.row("scope", "PASS" if ok else "FAIL", {"sources": ids, "default": default,
                                                            "per_source": {k: self._scope_summary(v) for k, v in results.items()}})

    async def _audio(self, seconds: float, sample_runtime: bool = False) -> dict:
        """RX audio over the websocket: frames, client-side dBFS, and (sample_runtime) one /api/v1/runtime read per second."""
        import aiohttp

        n, texts, size, dbfs, samples = 0, [], None, [], []
        gaps, previous = [], None
        started = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=seconds + 30)
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.ws_connect(self.base + "/api/v1/audio", max_msg_size=8 * 1024 * 1024) as ws:
                await ws.send_str(json.dumps({"type": "audio_start", "direction": "rx", "preferred_rx_codec": "pcm16",
                                              "client_id": self.client_id}))
                end = started + seconds
                next_sample = started + 1.0
                closed = None
                while time.monotonic() < end:
                    if sample_runtime and time.monotonic() >= next_sample:
                        next_sample += 1.0
                        try:
                            runtime = await asyncio.to_thread(self.get, "/api/v1/runtime")
                        except Exception as exc:
                            samples.append({"t_s": round(time.monotonic() - started, 1), "error": repr(exc)})
                        else:
                            session = pick(runtime, "audioSession") or {}
                            samples.append({"t_s": round(time.monotonic() - started, 1), "rxSilent": session.get("rxSilent"),
                                            "state": session.get("state"), "lastEvent": session.get("lastEvent"),
                                            "rx_level_dbfs": self._level(runtime), "numbers": interesting_numbers(runtime),
                                            "runtime": runtime if not samples else None})
                    wait = max(0.02, min(0.5, next_sample - time.monotonic())) if sample_runtime else end - time.monotonic()
                    try:
                        message = await ws.receive(timeout=wait)
                    except asyncio.TimeoutError:
                        continue
                    now = time.monotonic()
                    if message.type == aiohttp.WSMsgType.BINARY:
                        n += 1
                        size = size or len(message.data)
                        if previous is not None and now - previous > 1.0:
                            gaps.append(round(now - previous, 2))
                        previous = now
                        if n % 25 == 1 and len(message.data) > 8:
                            value = dbfs_of(message.data[8:])  # payload after the 8-byte header
                            if value is not None:
                                dbfs.append(value)
                    elif message.type == aiohttp.WSMsgType.TEXT:
                        if len(texts) < 6:
                            texts.append(message.data[:300])
                    else:
                        closed = str(message.type)
                        break
                await ws.send_str(json.dumps({"type": "audio_stop", "direction": "rx"}))
        return {"frames": n, "seconds": seconds, "elapsed_s": round(time.monotonic() - started, 2), "first_len": size, "texts": texts,
                "client_dbfs": {"min": min(dbfs) if dbfs else None, "max": max(dbfs) if dbfs else None, "n": len(dbfs)},
                "gaps_over_1s": gaps[:20], "closed": closed, "samples": samples}

    def row_audio(self) -> str:
        result = asyncio.run(self._audio(5.0))
        runtime = self.get("/api/v1/runtime")
        state = self.state()
        level = self._level(runtime)
        session = pick(runtime, "audioSession") or {}
        bridge = pick(runtime, "bridge") or {}
        result.update({
            "server_rx_level_dbfs": level,
            "audioSession": session,
            "bridge": {k: v for k, v in bridge.items() if k != "stats"},
            "bridge_stats": bridge.get("stats"),
            "audioReceive": state.get("audioReceive"),
        })
        self.save("audio.json", result)
        self.save("runtime-audio.json", runtime)
        ok = result["frames"] >= 100 and level is not None
        return self.row("audio", "PASS" if ok else "FAIL", {
            "frames_5s": result["frames"], "first_len": result["first_len"], "texts": result["texts"][:1],
            "server_rx_level_dbfs": level, "rxSilent": session.get("rxSilent"), "session_state": session.get("state"),
            "client_dbfs": result["client_dbfs"], "bridge": result["bridge"], "closed": result["closed"],
        })

    def _tune(self, mode: str, freq: int) -> dict:
        first = self.write("set_mode", mode, settle=12.0)
        second = self.write("set_freq", freq, settle=12.0)
        time.sleep(2.0)  # the slow tier re-reads width / narrow on its own cadence
        facts = self.facts(self.state())
        return {"set_mode": first, "set_freq": second, "match": first["match"] and second["match"], "facts": facts}

    def row_fm_scope(self) -> str:
        assert self.original is not None
        freq = self.args.fm_scope_freq
        self.moved_from = (self.original["mode"], self.original["freqHz"])
        tune = self._tune("FM", freq)
        self.save("fm-tune.json", tune)
        span = self.ui_span()
        scope = asyncio.run(self._scope("audio_fft", 10.0, span, None, 1024, 20.0))
        facts = self.facts(self.state())
        scope["state_after"] = facts
        scope["requested_span_hz"] = span
        self.save("fm-scope.json", scope)
        ok = tune["match"] and facts["freqHz"] == freq and facts["mode"] == "FM" and scope["grant"] == "granted" \
            and scope["frames"] >= 20 and scope["data_present"]
        return self.row("fm_scope", "PASS" if ok else "FAIL", {
            "freqHz": facts["freqHz"], "mode": facts["mode"], "tune_match": tune["match"],
            **self._scope_summary(scope), "span_hz": span,
            "coverage": (scope.get("settled_grant") or {}).get("coverage"),
        })

    def row_audio_run(self) -> str:
        seconds = float(self.args.audio_run)
        result = asyncio.run(self._audio(seconds, sample_runtime=True))
        samples = result["samples"]
        silent = [s for s in samples if s.get("rxSilent") is True]
        levels = [s["rx_level_dbfs"] for s in samples if isinstance(s.get("rx_level_dbfs"), (int, float))]
        transitions, previous_state = [], object()
        for s in samples:
            if s.get("state") != previous_state:
                transitions.append({"t_s": s.get("t_s"), "state": s.get("state"), "lastEvent": s.get("lastEvent")})
                previous_state = s.get("state")
        first = next((s["runtime"] for s in samples if s.get("runtime")), None)
        counters = {}
        if first is not None:
            try:  # the end values of every counter: one more read after the window
                last_runtime = self.get("/api/v1/runtime")
            except Exception:
                last_runtime = None
            if last_runtime is not None:
                a, b = interesting_numbers(first), interesting_numbers(last_runtime)
                for path in sorted(set(a) | set(b)):
                    if all(isinstance(x.get(path), (int, float)) and not isinstance(x.get(path), bool) for x in (a, b)):
                        counters[path] = {"first": a[path], "last": b[path], "delta": b[path] - a[path]}
        reopen = {k: v for k, v in counters.items() if re.search(r"reopen", k, re.I)}
        reopen_delta = sum(v["delta"] for v in reopen.values()) if reopen else None
        result.update({"transitions": transitions, "counters": counters})
        self.save("audio-run.json", result)
        ok = result["elapsed_s"] >= seconds - 1 and len(samples) >= seconds - 5 and not any("error" in s for s in samples) \
            and reopen_delta in (None, 0) and result["closed"] is None and result["frames"] >= AUDIO_RUN_MIN_FRAMES
        return self.row("audio_run", "PASS" if ok else "FAIL", {
            "seconds": result["elapsed_s"], "frames": result["frames"], "runtime_samples": len(samples),
            "sample_errors": sum(1 for s in samples if "error" in s),
            "silent_samples": len(silent), "silent_fraction": round(len(silent) / max(1, len(samples)), 3),
            "rx_level_dbfs": {"min": min(levels) if levels else None, "max": max(levels) if levels else None, "n": len(levels)},
            "client_dbfs": result["client_dbfs"],
            "audio_reopen_delta": reopen_delta, "reopen_counters": reopen,
            "state_transitions": transitions[:12], "gaps_over_1s": result["gaps_over_1s"][:10], "closed": result["closed"],
        })

    def row_af_restore(self) -> str:
        assert self.original is not None
        target = self.original["afLevel"]
        note = "restored to the original AF"
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            target, note = 0.0, "original AF not observed; restored to 0"
        record = self.write("set_af_level", float(target), settle=10.0)
        self.save("af-restore.json", record)
        if record["match"]:
            self.af_changed = False
        return self.row("af_restore", "PASS" if record["match"] else "FAIL",
                        {**record, "note": note, "original_af": self.original["afLevel"]})

    def row_af_diag(self) -> str:
        """Diagnostic: which AF levels does the radio actually apply? Ends on --af-target (accepted write with readback)."""
        target = self.args.af_target
        target_raw = round(target * 255)
        steps = []
        for raw in [int(x) for x in self.args.af_steps.split(",")]:
            record = self.write("set_af_level", raw / 255, settle=12.0)
            readback = None if record["readback"] is None else round(record["readback"] * 255, 3)
            steps.append({"requested_raw": raw, "http": record["http"], "reply": record["reply"], "readback_raw": readback,
                          "after_s": record["after_s"], "match": record["match"], "accepted": record["accepted"],
                          "readback_is_target": readback == target_raw})
            if readback == target_raw:
                break
        self.save("af-diag.json", steps)
        ok = bool(steps) and steps[-1]["readback_is_target"] and steps[-1]["accepted"]
        self.af_changed = not ok
        return self.row("af_diag", "PASS" if ok else "FAIL", {"target_raw": target_raw, "steps": steps})

    def restore_dial(self) -> dict | None:
        """Put the radio back on the frequency/mode recorded at connect, with readback."""
        if not self.moved_from:
            return None
        mode, freq = self.moved_from
        record = None
        for _ in range(2):
            record = self._tune(mode, freq)
            if record["match"]:
                self.moved_from = None
                break
        self.save("dial-restore.json" if record["match"] else "dial-restore.FAILED.json", record)
        return record


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", required=True)
    parser.add_argument("--radio", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--rows", required=True, help="comma-separated, in order")
    parser.add_argument("--rigctld", type=int)
    parser.add_argument("--expect-version", required=True, help="server version the info row must find (e.g. 3.6.0rc3)")
    parser.add_argument("--connect-timeout", type=float, default=120.0)
    parser.add_argument("--fm-scope-freq", type=int, default=146520000)
    parser.add_argument("--audio-run", type=float, default=300.0)
    parser.add_argument("--client-id", default="rx-rows")
    parser.add_argument("--af-target", type=float, default=0.0, help="af_diag: the AF level (normalized) to end on")
    parser.add_argument("--af-steps", default="2,13,26,2", help="af_diag: raw AF levels to write in order until the target reads back")
    args = parser.parse_args(argv)
    probe = Probe(args)
    rows = [r.strip() for r in args.rows.split(",") if r.strip()]
    rc = 0
    try:
        probe.wait_http(90.0)  # the server may still be opening the radio when its PID file appears
        for name in rows:
            getattr(probe, f"row_{name}")()
    except (urllib.error.URLError, OSError) as exc:
        print(f"server not reachable at {probe.base}: {exc}")
        probe.row("transport", "FAIL", {"error": repr(exc)})
        rc = 2
    except Exception as exc:
        import traceback

        traceback.print_exc()
        probe.row("probe", "FAIL", {"error": repr(exc)})
        rc = 2
    finally:
        # Always put the radio back: the dial first, then the AF gain, each with readback.
        try:
            restored = probe.restore_dial()
            if restored is not None:
                probe.row("dial_restore", "PASS" if restored["match"] else "FAIL",
                          {"mode": restored["facts"]["mode"], "freqHz": restored["facts"]["freqHz"], "match": restored["match"]})
            if probe.af_changed:
                probe.row_af_restore()
            state = probe.state()
            facts = probe.facts(state)
            probe.save("state-end.json", {"at_utc": now_iso(), "facts": facts, "state": state})
            probe.row("end_state", "PASS" if facts["ptt"] is False else "FAIL", {**facts, "ptt_true_samples": probe.ptt_true})
        except Exception as exc:
            probe.row("restore", "FAIL", {"error": repr(exc)})
            rc = 2
    verdicts = [probe.results.get(r) for r in rows]
    auto = {name: verdict for name, verdict in probe.results.items() if name not in rows}
    print(json.dumps({"rows": dict(zip(rows, verdicts)), "auto": auto, "ptt_true_samples": probe.ptt_true, "rows_file": probe.rows_path}))
    if rc == 0 and any(v != "PASS" for v in verdicts + list(auto.values())):
        rc = 4
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
