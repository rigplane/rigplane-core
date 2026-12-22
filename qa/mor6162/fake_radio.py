#!/usr/bin/env python3
"""CAT fake radio for MOR-6162 Hamlib/rigctld path validation.

A small stateful fake radio on a pseudo-terminal that answers the CAT
commands Hamlib's rigctld sends. Two dialects:

- ``kenwood``  — Kenwood dialect (TS-590SG, Hamlib model 2037)
- ``yaesu``    — Yaesu newcat dialect (FT-891, Hamlib model 1036)

The fake keeps state (frequency, mode, width, PTT, levels) so both
directions (app -> radio and radio -> app) can be checked. Every command
and reply is logged as one JSON line to the log file, so the run doubles
as evidence. A control socket (localhost TCP) lets the driver change
radio-side state (``set``) and dump state (``dump``) to prove the
radio -> app direction.

Written for MOR-6162; an original implementation, not copied from any
simulator source.
"""

from __future__ import annotations

import argparse
import json
import os
import pty
import re
import selectors
import socket
import sys
import termios
import threading
import time
import tty

# ---------------------------------------------------------------------------
# Shared radio state
# ---------------------------------------------------------------------------

KENWOOD_MODES = {
    "1": "LSB",
    "2": "USB",
    "3": "CW",
    "4": "FM",
    "5": "AM",
    "6": "FSK",
    "7": "CW-R",
    "9": "FSK-R",
}
YAESU_MODES = {
    "1": "LSB",
    "2": "USB",
    "3": "CW-U",
    "4": "FM",
    "5": "AM",
    "6": "RTTY-L",
    "7": "CW-L",
    "8": "DATA-L",
    "9": "RTTY-U",
    "A": "DATA-FM",
    "B": "FM-N",
    "C": "DATA-U",
    "D": "AM-N",
}


class RadioState:
    def __init__(self) -> None:
        self.freq_hz = 14_074_000
        self.mode = "2"  # USB in both dialect maps
        self.width_hz = 2400
        self.ptt = False
        self.af = 128  # 0..255
        self.rf = 200  # 0..255
        self.squelch = 20
        self.preamp = 0  # 0/1/2
        self.att = 0  # 0/1
        self.nb = 0
        self.nr = 0
        self.power = 50  # 0..100
        self.smeter = 9  # raw units
        self.narrow = 0
        self.agc = 1
        self.width_index = 14  # FT-891 SH index (see YaesuDialect)
        self.lock = threading.Lock()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "freq_hz": self.freq_hz,
                "mode": self.mode,
                "width_hz": self.width_hz,
                "ptt": self.ptt,
                "af": self.af,
                "rf": self.rf,
                "squelch": self.squelch,
                "preamp": self.preamp,
                "att": self.att,
                "nb": self.nb,
                "nr": self.nr,
                "power": self.power,
                "smeter": self.smeter,
                "narrow": self.narrow,
                "agc": self.agc,
                "width_index": self.width_index,
            }

    def apply(self, changes: dict) -> dict:
        with self.lock:
            for key, value in changes.items():
                if not hasattr(self, key):
                    raise KeyError(key)
                setattr(self, key, value)
        return self.snapshot()


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


class ExchangeLog:
    def __init__(self, path: str) -> None:
        self._fh = open(path, "a", buffering=1, encoding="utf-8")
        self._lock = threading.Lock()

    def log(self, direction: str, data: str, note: str | None = None) -> None:
        record = {
            "ts": round(time.time(), 3),
            "dir": direction,
            "data": data,
        }
        if note:
            record["note"] = note
        with self._lock:
            self._fh.write(json.dumps(record) + "\n")

    def close(self) -> None:
        self._fh.close()


# ---------------------------------------------------------------------------
# Dialect handlers. Each returns the reply string (without terminator) or
# None for "no reply" (a set command), or raises UnknownCommand.
# ---------------------------------------------------------------------------


class UnknownCommand(Exception):
    pass


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


class KenwoodDialect:
    """Kenwood CAT (TS-590SG flavour). Commands are 2 letters + args + ';'.

    Answer shapes verified against Hamlib 4.7.2's ts590.c/kenwood.c with
    ``rigctld -m 2037 -vvvvv``: IF is 37 chars with TX at [28], mode at
    [29], VFO at [30], split at [32]; PA answer is 4 chars with preamp at
    [2]; RA is 6 chars with ATT at [3]; SM0 answer is 7 chars; RM answer
    is the 24-char ``RM1....;RM2....;RM3....`` blob; SF answer is 15
    chars with the mode at [14].
    """

    name = "kenwood"

    def handle(self, st: RadioState, cmd: str) -> str | None:
        if len(cmd) < 2:
            raise UnknownCommand(cmd)
        op, arg = cmd[:2], cmd[2:]
        with st.lock:
            if op == "ID":
                return "ID023"  # TS-590SG radio ID
            if op == "TY":
                return "TYK 00"  # firmware type (ts590_get_info)
            if op == "KS":
                if arg:
                    return None
                return "KS020"
            if op == "FA" or op == "FB":
                if arg:
                    st.freq_hz = _clamp(int(arg), 0, 99_999_999_999)
                    return None
                return f"{op}{st.freq_hz:011d}"
            if op == "FR" or op == "FT":
                if arg:
                    return None
                return f"{op}0"
            if op == "SF":
                # TS-590 combined freq+mode: query "SF0"/"SF1" (3 chars),
                # set "SF0<11-digit freq><mode char>".
                if len(arg) > 1:
                    try:
                        st.freq_hz = _clamp(int(arg[1:12]), 0, 99_999_999_999)
                        st.mode = arg[12]
                    except (ValueError, IndexError):
                        pass
                    return None
                vfo = arg or "0"
                return f"SF{vfo}{st.freq_hz:011d}{st.mode}"
            if op == "MD":
                if arg:
                    if arg not in KENWOOD_MODES:
                        raise UnknownCommand(cmd)
                    st.mode = arg
                    return None
                return f"MD{st.mode}"
            if op == "FW":
                if arg:
                    st.width_hz = _clamp(int(arg), 0, 9999)
                    return None
                return f"FW{st.width_hz:04d}"
            if op == "SH":
                if arg:
                    return None
                return "SH08"
            if op == "SL":
                if arg:
                    return None
                return "SL00"
            if op == "TX":
                st.ptt = True
                return None
            if op == "RX":
                st.ptt = False
                return None
            if op == "AG":
                if arg:
                    st.af = _clamp(int(arg[-3:]), 0, 255)
                    return None
                return f"AG0{st.af:03d}"
            if op == "RG":
                if arg:
                    st.rf = _clamp(int(arg[-3:]), 0, 255)
                    return None
                return f"RG{st.rf:03d}"
            if op == "SQ":
                if arg:
                    st.squelch = _clamp(int(arg[-3:]), 0, 255)
                    return None
                return f"SQ0{st.squelch:03d}"
            if op == "PA":
                if arg:
                    st.preamp = _clamp(int(arg[0]), 0, 1)
                    return None
                return f"PA{st.preamp}0"  # 4 chars, preamp at [2]
            if op == "RA":
                if arg:
                    st.att = _clamp(int(arg[1] if len(arg) > 1 else arg[0]), 0, 1)
                    return None
                return f"RA0{st.att}00"  # 6 chars, ATT at [3]
            if op == "NB":
                if arg:
                    st.nb = _clamp(int(arg), 0, 2)
                    return None
                return f"NB{st.nb}"
            if op == "NR":
                if arg:
                    st.nr = _clamp(int(arg), 0, 2)
                    return None
                return f"NR{st.nr}"
            if op == "PC":
                if arg:
                    st.power = _clamp(int(arg), 0, 100)
                    return None
                return f"PC{st.power:03d}"
            if op == "SM":
                return f"SM0{st.smeter:04d}"  # 7 chars
            if op == "RM":
                # TS-590 combined meter read: SWR/COMP/ALC in one blob.
                return f"RM1{st.smeter:04d};RM20000;RM30000"
            if op == "ML":
                return "ML000"
            if op == "NL":
                return "NL000"
            if op == "RL":
                return "RL00"
            if op == "GT":
                if arg:
                    st.agc = _clamp(int(arg), 0, 3)
                    return None
                return f"GT{st.agc:03d}"
            if op == "AI":
                if arg:
                    return None
                return "AI0"
            if op == "PS":
                if arg:
                    return None
                return "PS1"
            if op == "IF":
                # 37-char IF frame (ts590 if_len=37): freq [2:13],
                # TX/RX at [28], mode at [29], VFO at [30], split at [32].
                frame = list("IF" + " " * 35)
                frame[2:13] = f"{st.freq_hz:011d}"
                frame[18:23] = "+0000"
                frame[23] = "0"  # RIT off
                frame[24] = "0"  # XIT off
                frame[28] = "1" if st.ptt else "0"
                frame[29] = st.mode
                frame[30] = "0"  # VFO A
                frame[32] = "0"  # no split
                return "".join(frame)
            if op == "DA":  # data mode
                if arg:
                    return None
                return "DA0"
            if op == "EX":
                return "EX0000000"
            if op == "SP":
                if arg:
                    return None
                return "SP0"
        raise UnknownCommand(cmd)


class YaesuDialect:
    """Yaesu newcat CAT (FT-891 flavour). Commands end with ';'."""

    name = "yaesu"

    def handle(self, st: RadioState, cmd: str) -> str | None:
        if len(cmd) < 2:
            raise UnknownCommand(cmd)
        op, arg = cmd[:2], cmd[2:]
        with st.lock:
            if op == "ID":
                return "ID0660"  # FT-891 radio ID
            if op == "KS":
                if arg:
                    return None
                return "KS020"
            if op == "FA":
                if arg:
                    st.freq_hz = _clamp(int(arg), 0, 999_999_999)
                    return None
                return f"FA{st.freq_hz:09d}"
            if op == "FB":
                if arg:
                    return None
                return f"FB{st.freq_hz:09d}"
            # Indexed commands: the query carries only the receiver index
            # (one char); a set carries index+value (two or more chars).
            if op == "MD":
                if len(arg) > 1:
                    mode = arg[-1]
                    if mode not in YAESU_MODES:
                        raise UnknownCommand(cmd)
                    st.mode = mode
                    return None
                return f"MD0{st.mode}"
            if op == "NA":  # narrow
                if len(arg) > 1:
                    st.narrow = _clamp(int(arg[-1]), 0, 1)
                    return None
                return f"NA0{st.narrow}"
            if op == "SH":  # width index on the FT-891 (not Hz); 14 is a
                # valid USB index, 24 is not (Hamlib newcat rejects it).
                if len(arg) > 1:
                    st.width_index = _clamp(int(arg[-2:]), 0, 24)
                    return None
                return f"SH0{min(st.width_index, 21):02d}"
            if op == "TX":
                if arg:
                    st.ptt = arg[-1] != "0"
                    return None
                return f"TX{1 if st.ptt else 0}"
            if op == "RX":
                st.ptt = False
                return None
            if op == "AG":
                if len(arg) > 1:
                    st.af = _clamp(int(arg[-3:]), 0, 255)
                    return None
                return f"AG0{st.af:03d}"
            if op == "RG":
                if len(arg) > 1:
                    st.rf = _clamp(int(arg[-3:]), 0, 255)
                    return None
                return f"RG0{st.rf:03d}"
            if op == "SQ":
                if len(arg) > 1:
                    st.squelch = _clamp(int(arg[-3:]), 0, 255)
                    return None
                return f"SQ0{st.squelch:03d}"
            if op == "PA":
                if len(arg) > 1:
                    st.preamp = _clamp(int(arg[-1]), 0, 2)
                    return None
                return f"PA0{st.preamp}"
            if op == "RA":
                if len(arg) > 1:
                    st.att = _clamp(int(arg[-1]), 0, 1)
                    return None
                return f"RA0{st.att}"
            if op == "NB":
                if len(arg) > 1:
                    st.nb = _clamp(int(arg[-1]), 0, 1)
                    return None
                return f"NB0{st.nb}"
            if op == "NR":
                if len(arg) > 1:
                    st.nr = _clamp(int(arg[-1]), 0, 1)
                    return None
                return f"NR0{st.nr}"
            if op == "PC":
                if arg:
                    st.power = _clamp(int(arg), 0, 100)
                    return None
                return f"PC{st.power:03d}"
            if op == "SM":
                return f"SM0{st.smeter:04d}"
            if op == "RM":  # meter read RM1..RM8
                which = arg or "1"
                return f"RM{which}{st.smeter:04d}"
            if op == "MS":  # meter select
                if arg:
                    return None
                return "MS0"
            if op == "PS":
                if arg:
                    return None
                return "PS1"
            if op == "AI":
                if arg:
                    return None
                return "AI0"
            if op == "IS":
                if len(arg) > 1:
                    return None
                return "IS0+0000"
            if op == "GT":
                if len(arg) > 1:
                    st.agc = _clamp(int(arg[-1]), 0, 3)
                    return None
                return f"GT0{st.agc}"
            if op == "FT":  # VFO TX select
                if arg:
                    return None
                return "FT2"
        raise UnknownCommand(cmd)


DIALECTS = {
    "kenwood": KenwoodDialect,
    "yaesu": YaesuDialect,
}


# ---------------------------------------------------------------------------
# PTY server
# ---------------------------------------------------------------------------


def serve_pty(
    master_fd: int,
    dialect: object,
    state: RadioState,
    log: ExchangeLog,
    stop: threading.Event,
) -> None:
    sel = selectors.DefaultSelector()
    sel.register(master_fd, selectors.EVENT_READ)
    buffer = b""
    while not stop.is_set():
        events = sel.select(timeout=0.2)
        for key, _mask in events:
            try:
                chunk = os.read(key.fd, 4096)
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while b";" in buffer:
                raw, buffer = buffer.split(b";", 1)
                cmd = raw.decode("ascii", errors="replace")
                if not cmd:
                    continue
                note = None
                try:
                    reply = dialect.handle(state, cmd)  # type: ignore[attr-defined]
                except UnknownCommand:
                    reply = "?"
                    note = "unknown"
                except Exception as exc:  # malformed argument
                    reply = "?"
                    note = f"error:{exc}"
                log.log("rx", cmd, note=note)
                if reply is not None:
                    log.log("tx", reply, note=note)
                    try:
                        os.write(master_fd, reply.encode("ascii") + b";")
                    except OSError:
                        return


def serve_control(sock: socket.socket, state: RadioState, stop: threading.Event) -> None:
    """Control channel: JSON lines in, JSON line out.

    {"set": {"freq_hz": 7100000}} -> state snapshot
    {"dump": true}                -> state snapshot
    """
    sock.settimeout(0.5)
    while not stop.is_set():
        try:
            conn, _ = sock.accept()
        except socket.timeout:
            continue
        except OSError:
            return
        with conn:
            try:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                request = json.loads(data.decode("utf-8") or "{}")
                if "set" in request:
                    snapshot = state.apply(request["set"])
                else:
                    snapshot = state.snapshot()
                conn.sendall(json.dumps(snapshot).encode("utf-8") + b"\n")
            except Exception as exc:
                try:
                    conn.sendall(
                        json.dumps({"error": str(exc)}).encode("utf-8") + b"\n"
                    )
                except OSError:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dialect", choices=sorted(DIALECTS), required=True)
    parser.add_argument(
        "--link",
        required=True,
        help="Symlink path to create for the slave pty (the 'serial device')",
    )
    parser.add_argument("--log", required=True, help="Exchange log (JSON lines)")
    parser.add_argument(
        "--ready",
        required=True,
        help="File to create once the pty is ready; contains slave path and control port",
    )
    parser.add_argument("--control-port", type=int, default=0)
    args = parser.parse_args()

    state = RadioState()
    dialect = DIALECTS[args.dialect]()
    log = ExchangeLog(args.log)

    master_fd, slave_fd = pty.openpty()
    tty.setraw(slave_fd)
    slave_name = os.ttyname(slave_fd)
    try:
        os.unlink(args.link)
    except FileNotFoundError:
        pass
    os.symlink(slave_name, args.link)

    control = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    control.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    control.bind(("127.0.0.1", args.control_port))
    control.listen(4)
    control_port = control.getsockname()[1]

    with open(args.ready, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "slave": slave_name,
                "link": args.link,
                "control_port": control_port,
                "pid": os.getpid(),
            },
            fh,
        )

    stop = threading.Event()
    threads = [
        threading.Thread(
            target=serve_pty, args=(master_fd, dialect, state, log, stop), daemon=True
        ),
        threading.Thread(
            target=serve_control, args=(control, state, stop), daemon=True
        ),
    ]
    for thread in threads:
        thread.start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        control.close()
        try:
            os.unlink(args.link)
        except FileNotFoundError:
            pass
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
