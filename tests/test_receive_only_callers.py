"""Every caller shows the receive-only refusal (MOR-7010, part 2).

A radio whose profile carries ``[receive_only]`` already refuses to transmit
at the radio seats (``tests/test_receive_only_profile.py``) and refuses
transmit audio at the session (``tests/test_receive_only_audio.py``). This
file carries that refusal to each caller through its public entry point: the
user-visible answer is asserted exactly, zero transmit bytes and zero audio
frames reach the fake radio, and receiving still works afterwards. For each,
the same call on the same rig without ``[receive_only]`` behaves as before.

Shared rig fixtures come from ``tests/test_receive_only_profile.py`` by
import, never by copy. Nothing here waits on a clock.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from tci_adapter_stub import (
    StubAuthority,
    StubCommandQueue,
    StubCommandService,
    make_handler,
)
from test_audio_bridge import _bridge_backend
from test_managed_tx_effect_lane import FakeActuator, effect, settle
from test_receive_only_audio import _RX_PACKET, _network_radio
from test_receive_only_profile import (
    FRAMES,
    RIGS_DIR,
    _connected_radio,
    _declared_read_bodies,
    _load_receive_only_profile,
)

from rigplane.audio.bridge import AudioBridge
from rigplane.core.exceptions import CommandError
from rigplane.core.state_store import StateStore
from rigplane.profiles import discover_rigs
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.runtime.managed_tx_effect_lane import ManagedTxEffectLane
from rigplane.runtime.managed_tx_state import (
    ActuationOperation,
    ActuationResult,
    EffectToken,
)
from rigplane.runtime.tx_interlock import TxInterlockRefusal
from rigplane.tci_adapter.notifier import TciNotifier
from rigplane.web.handlers.control import ControlHandler
from rigplane.web.protocol import decode_json
from rigplane.web.server import _command_error_code

_MODEL = "IC-7300"


def _normal_profile() -> Any:
    """The shipped IC-7300 profile: the same rig without ``[receive_only]``."""
    return discover_rigs(RIGS_DIR)[_MODEL].to_profile()


def _normal_radio() -> Any:
    return _connected_radio(_normal_profile())


# ---------------------------------------------------------------------------
# Web: HTTP batch error code
# ---------------------------------------------------------------------------


def test_http_batch_error_code_reports_receive_only() -> None:
    refusal = TxInterlockRefusal("PTT on refused", reason_code="receive_only")
    assert _command_error_code(refusal) == "receive_only"
    # Every other command failure keeps its generic code.
    assert _command_error_code(CommandError("boom")) == "command_failed"


# ---------------------------------------------------------------------------
# Web: WebSocket command path
# ---------------------------------------------------------------------------


class _Ws:
    """Minimal control-channel socket: records text frames."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


def _ws_handler(radio: Any) -> tuple[ControlHandler, _Ws]:
    ws = _Ws()
    handler = ControlHandler(
        ws=ws,  # type: ignore[arg-type]
        radio=radio,
        server_version="test",
        radio_model=_MODEL,
    )
    return handler, ws


async def test_ws_command_shows_receive_only_and_keeps_receiving(
    tmp_path: Path,
) -> None:
    profile = _load_receive_only_profile(
        tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
    )
    radio, transport = _connected_radio(profile)
    handler, ws = _ws_handler(radio)

    async def _enqueue(name: str, params: dict[str, Any], **kwargs: Any) -> Any:
        await radio.set_ptt(True)
        return {}

    handler._enqueue_command = _enqueue  # type: ignore[method-assign]
    await handler._respond_to_command(1, "ptt_on", {})  # noqa: SLF001
    assert len(ws.sent) == 1
    frame = decode_json(ws.sent[0])
    assert frame["ok"] is False
    assert frame["error"] == "receive_only"
    assert "receive-only" in frame["message"]
    assert transport.sent_packets == []

    # Receiving still works on the same connection.
    assert (
        await radio._send_civ_raw(  # noqa: SLF001
            FRAMES[_MODEL]["get_freq"], wait_response=False
        )
        is None
    )
    assert transport.sent_packets == [FRAMES[_MODEL]["get_freq"]]


async def test_ws_command_on_normal_rig_still_keys(tmp_path: Path) -> None:
    radio, transport = _normal_radio()
    handler, ws = _ws_handler(radio)

    async def _enqueue(name: str, params: dict[str, Any], **kwargs: Any) -> Any:
        await radio.set_ptt(True)
        return {}

    handler._enqueue_command = _enqueue  # type: ignore[method-assign]
    await handler._respond_to_command(1, "ptt_on", {})  # noqa: SLF001
    frame = decode_json(ws.sent[0])
    assert frame["ok"] is True
    assert transport.sent_packets == [FRAMES[_MODEL]["ptt_on"]]


# ---------------------------------------------------------------------------
# rigctld
# ---------------------------------------------------------------------------


def _rigctld_handler(radio: Any) -> RigctldHandler:
    return RigctldHandler(radio, RigctldConfig())  # type: ignore[arg-type]


async def test_rigctld_ptt_on_refused_ptt_off_passes(tmp_path: Path) -> None:
    profile = _load_receive_only_profile(
        tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
    )
    radio, transport = _connected_radio(profile)
    handler = _rigctld_handler(radio)

    refused = await handler.execute(parse_line(b"T 1"))
    assert refused.error == HamlibError.ERJCTED
    assert int(refused.error) != 0
    assert transport.sent_packets == []

    passed = await handler.execute(parse_line(b"T 0"))
    assert passed.ok, passed
    assert transport.sent_packets == [FRAMES[_MODEL]["ptt_off"]]
    handler.stop_key_down_backstop()


async def test_rigctld_tuner_and_raw_tx_frames_refused(tmp_path: Path) -> None:
    profile = _load_receive_only_profile(
        tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
    )
    radio, transport = _connected_radio(profile)
    handler = _rigctld_handler(radio)

    tuner = await handler.execute(parse_line(b"U TUNER 1"))
    assert tuner.error == HamlibError.ERJCTED

    raw_ptt = " ".join(f"{byte:02X}" for byte in FRAMES[_MODEL]["ptt_on"])
    raw = await handler.execute(parse_line(f"w {raw_ptt}".encode("ascii")))
    assert raw.error == HamlibError.ERJCTED

    raw_cw = " ".join(f"{byte:02X}" for byte in FRAMES[_MODEL]["cw_text_hi"])
    cw = await handler.execute(parse_line(f"w {raw_cw}".encode("ascii")))
    assert cw.error == HamlibError.ERJCTED

    assert transport.sent_packets == []
    handler.stop_key_down_backstop()


async def test_rigctld_freq_polling_goes_on_after_a_refused_key(
    tmp_path: Path,
) -> None:
    profile = _load_receive_only_profile(
        tmp_path, _MODEL, allowed=_declared_read_bodies(_MODEL)
    )
    radio, transport = _connected_radio(profile)
    handler = _rigctld_handler(radio)

    assert (await handler.execute(parse_line(b"T 1"))).error == HamlibError.ERJCTED
    radio.radio_state.main.freq = 14_074_000
    before = list(transport.sent_packets)
    polled = await handler.execute(parse_line(b"f"))
    assert polled.ok, polled
    assert polled.values == ["14074000"]
    assert transport.sent_packets == before
    handler.stop_key_down_backstop()


async def test_rigctld_ptt_on_normal_rig_still_keys() -> None:
    radio, transport = _normal_radio()
    handler = _rigctld_handler(radio)

    keyed = await handler.execute(parse_line(b"T 1"))
    assert keyed.ok, keyed
    assert transport.sent_packets == [FRAMES[_MODEL]["ptt_on"]]

    unkeyed = await handler.execute(parse_line(b"T 0"))
    assert unkeyed.ok, unkeyed
    assert transport.sent_packets[-1] == FRAMES[_MODEL]["ptt_off"]
    handler.stop_key_down_backstop()


# ---------------------------------------------------------------------------
# TCI
# ---------------------------------------------------------------------------


def _receive_only_notifier(radio: Any, *, managed_present: bool) -> TciNotifier:
    return TciNotifier(radio=radio, store=StateStore(), managed_present=managed_present)


async def test_tci_identity_says_receive_only_whatever_managed_present(
    tmp_path: Path,
) -> None:
    profile = _load_receive_only_profile(tmp_path, _MODEL)
    radio, _transport = _connected_radio(profile)
    for managed_present in (False, True):
        lines = _receive_only_notifier(
            radio, managed_present=managed_present
        ).identity_lines()
        assert "receive_only:true;" in lines


async def test_tci_tx_enable_refuses_for_receive_only_radio(tmp_path: Path) -> None:
    profile = _load_receive_only_profile(tmp_path, _MODEL)
    radio, _transport = _connected_radio(profile)

    managed = make_handler(
        radio=radio,
        store=StateStore(),
        authority=StubAuthority(),
        queue=StubCommandQueue(),
        service=StubCommandService(),
    )
    outcome = await managed.on_command("tx_enable", ("0",))
    assert outcome.to_sender == ("tx_enable:0,false;",)

    unmanaged = make_handler(radio=radio, store=StateStore())
    outcome = await unmanaged.on_command("tx_enable", ("0",))
    assert outcome.to_sender == ("tx_enable:0,false;",)


async def test_tci_tx_enable_on_normal_rig_is_unchanged() -> None:
    radio, _transport = _normal_radio()
    managed = make_handler(
        radio=radio,
        store=StateStore(),
        authority=StubAuthority(),
        queue=StubCommandQueue(),
        service=StubCommandService(),
    )
    outcome = await managed.on_command("tx_enable", ("0",))
    assert outcome.to_sender == ("tx_enable:0,true;",)
    lines = _receive_only_notifier(radio, managed_present=True).identity_lines()
    assert "receive_only:false;" in lines


# ---------------------------------------------------------------------------
# Managed TX
# ---------------------------------------------------------------------------


async def test_managed_lane_rejects_receive_only_key_without_retry() -> None:
    actuator = FakeActuator()
    actuator.actions[ActuationOperation.PTT_ON] = TxInterlockRefusal(
        "PTT on refused: the radio profile is receive-only",
        reason_code="receive_only",
    )
    lane = ManagedTxEffectLane(actuator)
    requested = effect()
    settled = await settle(lane, requested)
    assert settled.result is ActuationResult.REJECTED
    assert settled.error == "receive_only"
    assert settled.refusal_reason is None
    assert settled.delivered is False
    assert [call[1] for call in actuator.calls] == [ActuationOperation.PTT_ON]


async def test_managed_lane_keeps_other_interlock_refusals_uncertain() -> None:
    actuator = FakeActuator()
    actuator.actions[ActuationOperation.PTT_ON] = TxInterlockRefusal(
        "RF state is unknown", reason_code="rf_state_unknown"
    )
    lane = ManagedTxEffectLane(actuator)
    settled = await settle(lane, effect())
    assert settled.result is ActuationResult.UNCERTAIN


async def test_managed_actuate_passes_receive_only_refusal_through(
    tmp_path: Path,
) -> None:
    profile = _load_receive_only_profile(tmp_path, _MODEL)
    radio, transport = _connected_radio(profile)
    with pytest.raises(TxInterlockRefusal) as excinfo:
        await radio.actuate(
            EffectToken(7, 3, "attempt-1"),
            ActuationOperation.PTT_ON,
            is_current=lambda: True,
        )
    assert excinfo.value.reason_code == "receive_only"
    assert transport.sent_packets == []


async def test_managed_actuate_on_normal_rig_still_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, _transport = _connected_radio(_normal_profile())
    calls: list[bytes] = []

    async def _fake_send(frame: bytes, **kwargs: Any) -> None:
        calls.append(frame)
        return None

    monkeypatch.setattr(radio, "_send_civ_raw", _fake_send)
    result = await radio.actuate(
        EffectToken(7, 3, "attempt-1"),
        ActuationOperation.PTT_ON,
        is_current=lambda: True,
    )
    assert result is ActuationResult.ACCEPTED
    assert calls == [FRAMES[_MODEL]["ptt_on"]]


# ---------------------------------------------------------------------------
# Audio bridge
# ---------------------------------------------------------------------------


async def test_audio_bridge_runs_rx_only_for_receive_only_radio(
    tmp_path: Path,
) -> None:
    radio, stream = _network_radio(tmp_path, receive_only=True)
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    await bridge.start()
    try:
        assert bridge.direction == "RX only"
        assert stream.start_tx_count == 0
        assert stream.tx_frames == []

        stream.emit_rx(_RX_PACKET)
        for _ in range(20):
            await asyncio.sleep(0)
        written = [frame for s in backend.tx_streams for frame in s.written_frames]
        assert len(written) >= 1
    finally:
        await bridge.stop()


async def test_audio_bridge_normal_rig_still_arms_tx(tmp_path: Path) -> None:
    radio, _stream = _network_radio(tmp_path, receive_only=False)
    assert radio.is_receive_only is False
    backend = _bridge_backend()
    bridge = AudioBridge(radio, device_name="RigPlane Virtual Cable", backend=backend)
    assert bridge.direction == "RX+TX"


# ---------------------------------------------------------------------------
# Hamlib bridge
# ---------------------------------------------------------------------------


class _PipeSub:
    def __init__(self, registry: list[Any], callback: Any) -> None:
        self._registry = registry
        self._callback = callback

    def close(self) -> None:
        try:
            self._registry.remove(self._callback)
        except ValueError:
            pass


class _PipeRadio:
    """Raw CI-V pipe double that refuses TX when told to."""

    def __init__(self, *, receive_only: bool) -> None:
        self.receive_only = receive_only
        self.sent: list[bytes] = []
        self._listeners: list[Any] = []

    async def send_civ_raw_fire_and_forget(self, frame: bytes) -> None:
        if self.receive_only:
            raise TxInterlockRefusal(
                "CI-V frame refused: the radio profile is receive-only",
                reason_code="receive_only",
            )
        self.sent.append(frame)

    def add_raw_civ_listener(self, callback: Any) -> _PipeSub:
        self._listeners.append(callback)
        return _PipeSub(self._listeners, callback)


async def _read_exactly(reader: asyncio.StreamReader, count: int) -> bytes:
    return await asyncio.wait_for(reader.readexactly(count), timeout=5.0)


async def test_hamlib_bridge_answers_nak_for_receive_only_frame() -> None:
    from rigplane.hamlib_bridge import HamlibBridge

    radio = _PipeRadio(receive_only=True)
    bridge = HamlibBridge(radio, model="3078")
    await bridge.open_transport()
    reader, writer = await asyncio.open_connection("127.0.0.1", bridge.back_port)
    try:
        frame = FRAMES[_MODEL]["ptt_on"]
        writer.write(frame)
        await writer.drain()
        nak = await _read_exactly(reader, 6)
        assert nak == bytes((0xFE, 0xFE, frame[3], frame[2], 0xFA, 0xFD))
        assert radio.sent == []
    finally:
        writer.close()
        await bridge.stop()


async def test_hamlib_bridge_forwards_for_normal_rig() -> None:
    from rigplane.hamlib_bridge import HamlibBridge

    radio = _PipeRadio(receive_only=False)
    bridge = HamlibBridge(radio, model="3078")
    await bridge.open_transport()
    _, writer = await asyncio.open_connection("127.0.0.1", bridge.back_port)
    try:
        frame = FRAMES[_MODEL]["ptt_on"]
        writer.write(frame)
        await writer.drain()
        await asyncio.sleep(0.05)
        assert radio.sent == [frame]
    finally:
        writer.close()
        await bridge.stop()
