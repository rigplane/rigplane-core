"""Deterministic injection for CI-V ownership diagnostics; no sockets."""

import struct

from rigplane_testkit.icom import MockIcomRadio
from testkit.test_simulator_faults import _openclose


def test_openclose_history_exposes_late_open(monkeypatch, virtual_clock):
    sim = MockIcomRadio(scope_stream=True, clock=virtual_clock)
    sent = []
    monkeypatch.setattr(sim, "_send", lambda *args: sent.append(args[1]))
    old = ("127.0.0.1", 44846)
    current = ("127.0.0.1", 47909)

    def deliver(addr, seq, operation=4):
        packet = bytearray(_openclose(seq=seq))
        sender = 0x10000 | addr[1]
        struct.pack_into("<I", packet, 8, sender)
        packet[0x15] = operation
        sim._handle_civ(bytes(packet), addr, 0, sender, seq, None)

    deliver(old, 1)
    deliver(current, 1)
    deliver(old, 1)  # replay an already consumed open after the new owner opens
    history = sim.civ_openclose_history
    assert len(history) == 3
    assert [e["decision"] for e in history] == ["accepted_open"] * 3
    assert [e["sequence_processed"] for e in history] == [True, True, False]
    assert history[-1]["owner_before"] == (current, 0x1BB25)
    assert history[-1]["owner_after"] == (old, 0x1AF2E)
    assert history[-1]["next_expected_before"] == 2
    assert history[-1]["scope_open_after"] is True

    frame = bytes.fromhex("fe fe 98 e0 27 10 fd")
    packet = bytearray(0x15 + len(frame))
    struct.pack_into("<H", packet, 0x11, len(frame))
    packet[0x15:] = frame
    sim._handle_civ_data(bytes(packet), current, 0x1BB25, None)
    assert sent[-1][0x15:] == bytes.fromhex("fe fe e0 98 fa fd")

    deliver(current, 2, operation=0)
    assert history[-1]["decision"] == "ignored_foreign_close"
    assert history[-1]["scope_open_after"] is True
    deliver(old, 2, operation=0)
    assert history[-1]["decision"] == "accepted_close"
    assert history[-1]["scope_open_after"] is False
    deliver(old, 3)
    assert history[-1]["decision"] == "accepted_open"
    assert history[-1]["scope_open_after"] is True

    sim._fence_civ_until_open = True
    deliver(current, 3)
    assert history[-1]["decision"] == "ignored_fenced_open"
    assert history[-1]["sequence_processed"] is None
    assert history[-1]["owner_after"] == (old, 0x1AF2E)
