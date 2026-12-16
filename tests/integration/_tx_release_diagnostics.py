"""Bounded PTT wire/readback trace for simulator integration failures."""

from __future__ import annotations

import json
import time
from collections import Counter, deque
from typing import Any

import pytest


class TxReleaseDiagnostics:
    def __init__(self, sim: Any, radio: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sim, self.radio = sim, radio
        self.events: deque[dict[str, Any]] = deque(maxlen=256)
        self.counts: Counter[str] = Counter()
        self.started = time.monotonic()
        handle, send = sim._handle_civ, sim._send
        dispatch, read = sim._dispatch_civ, radio.read_transmit_state
        raw = radio._send_civ_raw

        def handle_civ(data, addr, ptype, sender_id, seq, proto):
            frame = self._frame(data)
            if frame is not None and frame[4:6] == b"\x1c\x00":
                gap = sim._civ_gap.get((addr, sender_id))
                self._note(
                    "sim-ingress",
                    frame=frame.hex(),
                    source=addr,
                    sender=sender_id,
                    seq=seq,
                    fenced=sim._civ_fenced(addr, sender_id),
                    stream_owner=[sim._civ_owner_addr, sim._civ_owner_id],
                    allowed_open=[sim._fence_login_ip, sim._fence_login_civ_port],
                    next_expected=None if gap is None else gap.next_expected,
                    missing_count=0 if gap is None else len(gap.missing),
                    missing=[] if gap is None else sorted(gap.missing)[:16],
                    held_count=0 if gap is None else len(gap.held),
                    held=[] if gap is None else sorted(gap.held)[:16],
                )
            elif len(data) == 0x16:
                self._note(
                    "sim-openclose",
                    source=addr,
                    sender=sender_id,
                    seq=seq,
                    action=data[0x15],
                    allowed=sim._fence_open_allowed_for(addr),
                )
            return handle(data, addr, ptype, sender_id, seq, proto)

        def send_civ(proto, pkt, addr, label):
            frame = self._frame(pkt) if label == "civ" else None
            if frame is not None and frame[4] in (0x1C, 0xFA, 0xFB):
                self._note("sim-outbound", frame=frame.hex(), destination=addr)
            return send(proto, pkt, addr, label)

        def dispatch_civ(cmd, payload, sender):
            response = dispatch(cmd, payload, sender)
            if cmd == 0x1C and payload[:1] == b"\x00":
                self._note(
                    "sim-processed",
                    payload=payload.hex(),
                    response=None if response is None else response.hex(),
                )
            return response

        async def read_ptt(*args, **kwargs):
            self._note("client-read-start", state=self._state())
            try:
                result = await read(*args, **kwargs)
            except BaseException as exc:
                self._note("client-read-error", error=type(exc).__name__)
                raise
            self._note(
                "client-read-result",
                value=result.value,
                failure=result.failure,
                verified=result.verified_readback,
                state=self._state(),
            )
            return result

        async def send_raw(frame, *args, **kwargs):
            if frame[4:7] != b"\x1c\x00\x00":
                return await raw(frame, *args, **kwargs)
            self._note("client-off-start", state=self._state())
            try:
                reply = await raw(frame, *args, **kwargs)
            except BaseException as exc:
                self._note("client-off-error", error=type(exc).__name__)
                raise
            self._note(
                "client-off-result",
                command=None if reply is None else reply.command,
                state=self._state(),
            )
            return reply

        monkeypatch.setattr(sim, "_handle_civ", handle_civ)
        monkeypatch.setattr(sim, "_send", send_civ)
        monkeypatch.setattr(sim, "_dispatch_civ", dispatch_civ)
        monkeypatch.setattr(radio, "read_transmit_state", read_ptt)
        monkeypatch.setattr(radio, "_send_civ_raw", send_raw)

    @staticmethod
    def _frame(packet: bytes) -> bytes | None:
        frame = packet[0x15:]
        return frame if frame.startswith(b"\xfe\xfe") and len(frame) >= 6 else None

    def _note(self, event: str, **fields: Any) -> None:
        self.counts[event] += 1
        self.events.append(
            dict(t=time.monotonic() - self.started, event=event, **fields)
        )

    def _state(self) -> dict[str, Any]:
        radio = self.radio
        transport = radio._civ_transport
        udp = None if transport is None else transport._udp_transport
        ledger = radio._civ_runtime._ptt_ledger
        return dict(
            epoch=radio._civ_epoch,
            connected=radio.connected,
            ready=radio.radio_ready,
            recovering=radio._civ_recovering,
            local=None if udp is None else udp.get_extra_info("sockname"),
            peer=None if udp is None else udp.get_extra_info("peername"),
            client_ports=[radio._civ_port, radio._audio_port],
            sim_ports=[self.sim.control_port, self.sim.civ_port, self.sim.audio_port],
            token_matches=radio._token == self.sim.token,
            owed=None if ledger is None else ledger.owed_count,
            orphans=None if ledger is None else ledger.orphan_count,
            quarantine_until=None if ledger is None else ledger.quarantine_until,
            ack_unclaimed_at=radio._civ_request_tracker.ack_unclaimed_at,
        )

    def dump(self) -> str:
        return json.dumps(
            dict(
                state=self._state(),
                counts=dict(self.counts),
                events=list(self.events),
                ptt_writes=self.sim.ptt_set_writes,
            ),
            sort_keys=True,
        )
