from __future__ import annotations

import asyncio
import json
import struct
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from _caps import FULL_ICOM_CAPS
from rigplane.audio import AudioPacket
from rigplane.audio.bus import AudioBus
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.profiles import resolve_radio_profile
from rigplane.profiles.control_domain import validate_control_raw_value
from rigplane.audio.route import AudioConfigSource, AudioStreamContract
from rigplane.core.command_dispatch import CommandUnsupportedError
from rigplane.core.exceptions import CommandError
from rigplane.commands import CONTROLLER_ADDR, build_civ_frame, parse_civ_frame
from rigplane.core.radio_protocol import AudioCapable
from rigplane.core.state_pipeline_contracts import (
    CommandIntent,
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.testing.timing import VirtualClock, virtual_clock
from rigplane.runtime.radio import IcomRadio
from rigplane.runtime.managed_tx_state import ManagedTxOutcome
from rigplane.scope import ScopeFrame
from rigplane.types import AudioCodec
from support.key_registry import KeyRegistry
from rigplane.web import server as server_module
from rigplane.web.handlers import (
    AudioBroadcaster,
    AudioHandler,
    ControlHandler,
)
from rigplane.web.handlers import audio as audio_module
from rigplane.web.handlers.audio import browser_tx_audio_facts
from rigplane.web.protocol import (
    AUDIO_CODEC_OPUS,
    AUDIO_CODEC_PCM16,
    AUDIO_HEADER_SIZE,
    MSG_TYPE_AUDIO_RX,
    MSG_TYPE_AUDIO_TX,
    decode_json,
    encode_json,
)
from rigplane.web.radio_poller import (
    CommandQueue,
    QuickDwTrigger,
    QuickSplitTrigger,
    ResetFilterWidth,
    SelectVfo,
    SetAgc,
    SetAgcTimeConstant,
    SetAutoNotch,
    SetBand,
    SetCompressor,
    SetCompressorLevel,
    SetBreakIn,
    SetCwPitch,
    SetDataMode,
    SetKeySpeed,
    SetDialLock,
    SetDigiSel,
    SetDualWatch,
    SetFilter,
    SetFilterShape,
    SetFilterWidth,
    SetFreq,
    SetIpPlus,
    SetManualNotch,
    SetMicGain,
    SetMode,
    SetMonitor,
    SetMonitorGain,
    SetNB,
    SetNBLevel,
    SetNotchFilter,
    SetNR,
    SetNRLevel,
    SetPbtInner,
    SetPbtOuter,
    SetPower,
    SetPreamp,
    SetRitFrequency,
    SetRitStatus,
    SetRitTxStatus,
    SetScopeEdge,
    SetScopeRef,
    SetScopeRbw,
    SetScopeVbw,
    SetSplit,
    Speak,
    SetVox,
    SwitchScopeReceiver,
    VfoEqualize,
    VfoSwap,
)
from rigplane.web.runtime_helpers import runtime_capabilities
from rigplane.web.server import WebServer
from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT


def _normalized_level_wire_vectors() -> list[str]:
    catalog = (Path(__file__).parents[1] / "docs/api/command-catalog.md").read_text()
    block = catalog.split("<!-- normalized-level-wire-vectors:start -->", 1)[1]
    block = block.split("<!-- normalized-level-wire-vectors:end -->", 1)[0]
    return [line for line in block.splitlines() if line.startswith("{")]


class _RelayRadio:
    """Concrete legacy-audio supplier with the broadcaster's bus route."""

    def __init__(
        self,
        *,
        codec: AudioCodec = AudioCodec.PCM_1CH_16BIT,
        sample_rate: int = 48_000,
        start_error: Exception | None = None,
    ) -> None:
        self.capabilities = {"audio"}
        self.audio_codec = codec
        self.audio_sample_rate = sample_rate
        self._start_rx = AsyncMock(side_effect=start_error)
        self._stop_rx = AsyncMock()
        self._start_tx = AsyncMock()
        self._push_tx = AsyncMock()
        self._stop_tx = AsyncMock()
        self.audio_bus = AudioBus(self)

    async def start_audio_rx_opus(self, callback, **kwargs) -> None:
        await self._start_rx(callback, **kwargs)

    async def stop_audio_rx_opus(self) -> None:
        await self._stop_rx()

    start_audio_rx_pcm = start_audio_rx_opus
    stop_audio_rx_pcm = stop_audio_rx_opus

    async def start_audio_tx_opus(self, **kwargs) -> None:
        await self._start_tx(**kwargs)

    async def push_audio_tx_opus(self, data: bytes) -> None:
        await self._push_tx(data)

    async def stop_audio_tx_opus(self) -> None:
        await self._stop_tx()

    start_audio_tx_pcm = start_audio_tx_opus
    push_audio_tx_pcm = push_audio_tx_opus
    stop_audio_tx_pcm = stop_audio_tx_opus

    async def get_audio_stats(self) -> dict[str, int]:
        return {"sample_rate": self.audio_sample_rate}


def _capable_radio() -> SimpleNamespace:
    """Radio mock that satisfies PowerControlCapable, LevelsCapable, ScopeCapable for enqueue tests.

    All ScopeCapable attrs must be explicitly set on SimpleNamespace; Python 3.12+
    runtime_checkable Protocol uses inspect.getattr_static which does not call __getattr__.
    """
    return SimpleNamespace(
        capabilities=set(FULL_ICOM_CAPS),
        profile=resolve_radio_profile(model="IC-7610"),
        # PowerControlCapable members — set_rf_power, get_rf_power,
        # get_powerstat, set_powerstat, native_power_unit. Required
        # in full so ``isinstance(radio, PowerControlCapable)`` in
        # the control handler narrows correctly (gap previously
        # masked by the legacy CAP_POWER_CONTROL string-cap gate).
        set_rf_power=AsyncMock(),
        get_rf_power=AsyncMock(return_value=0),
        get_powerstat=AsyncMock(return_value=True),
        set_powerstat=AsyncMock(),
        native_power_unit="raw_255",
        supports_command=MagicMock(return_value=True),
        set_rf_gain=AsyncMock(),
        set_af_level=AsyncMock(),
        set_squelch=AsyncMock(),
        get_nr_level=AsyncMock(return_value=0),
        get_nb_level=AsyncMock(return_value=0),
        get_mic_gain=AsyncMock(return_value=0),
        get_drive_gain=AsyncMock(return_value=0),
        set_drive_gain=AsyncMock(),
        get_compressor_level=AsyncMock(return_value=0),
        # ScopeCapable protocol attrs (all required for isinstance check)
        enable_scope=AsyncMock(),
        disable_scope=AsyncMock(),
        on_scope_data=MagicMock(),
        scope_stream=MagicMock(),
        capture_scope_frame=AsyncMock(),
        capture_scope_frames=AsyncMock(),
        get_scope_during_tx=AsyncMock(return_value=False),
        set_scope_during_tx=AsyncMock(),
        get_scope_center_type=AsyncMock(return_value=0),
        set_scope_center_type=AsyncMock(),
        get_scope_edge=AsyncMock(return_value=1),
        set_scope_edge=AsyncMock(),
        get_scope_fixed_edge=AsyncMock(),
        set_scope_fixed_edge=AsyncMock(),
        get_scope_vbw=AsyncMock(return_value=False),
        set_scope_vbw=AsyncMock(),
        get_scope_rbw=AsyncMock(return_value=0),
        set_scope_rbw=AsyncMock(),
        # AdvancedControlCapable protocol attrs
        send_cw_text=AsyncMock(),
        stop_cw_text=AsyncMock(),
        set_attenuator=AsyncMock(),
        set_attenuator_level=AsyncMock(),
        project_attenuator_observation_value=lambda db: int(db),
        get_attenuator_level=AsyncMock(return_value=0),
        set_preamp=AsyncMock(),
        get_preamp=AsyncMock(return_value=0),
        set_antenna_1=AsyncMock(),
        set_antenna_2=AsyncMock(),
        set_rx_antenna_ant1=AsyncMock(),
        set_rx_antenna_ant2=AsyncMock(),
        get_antenna_1=AsyncMock(return_value=0),
        get_antenna_2=AsyncMock(return_value=0),
        get_rx_antenna_ant1=AsyncMock(return_value=0),
        get_rx_antenna_ant2=AsyncMock(return_value=0),
        set_system_date=AsyncMock(),
        get_system_date=AsyncMock(return_value=(2026, 1, 1)),
        set_system_time=AsyncMock(),
        get_system_time=AsyncMock(return_value=(0, 0)),
        set_dual_watch=AsyncMock(),
        get_dual_watch=AsyncMock(return_value=False),
        set_tuner_status=AsyncMock(),
        get_tuner_status=AsyncMock(return_value=0),
        set_acc1_mod_level=AsyncMock(),
        set_usb_mod_level=AsyncMock(),
        set_lan_mod_level=AsyncMock(),
        set_agc=AsyncMock(),
        set_compressor=AsyncMock(),
        set_compressor_level=AsyncMock(),
        set_cw_pitch=AsyncMock(),
        set_key_speed=AsyncMock(),
        set_break_in=AsyncMock(),
        set_data_mode=AsyncMock(),
        set_dial_lock=AsyncMock(),
        set_mic_gain=AsyncMock(),
        set_monitor=AsyncMock(),
        set_monitor_gain=AsyncMock(),
        set_nb=AsyncMock(),
        set_nb_level=AsyncMock(),
        set_nr=AsyncMock(),
        set_nr_level=AsyncMock(),
        set_notch_filter=AsyncMock(),
        set_ip_plus=AsyncMock(),
        set_digisel=AsyncMock(),
        set_filter=AsyncMock(),
        set_filter_shape=AsyncMock(),
        set_auto_notch=AsyncMock(),
        set_manual_notch=AsyncMock(),
        get_auto_notch=AsyncMock(return_value=False),
        get_manual_notch=AsyncMock(return_value=False),
        set_agc_time_constant=AsyncMock(),
        set_vox=AsyncMock(),
        get_vox=AsyncMock(return_value=False),
        get_dial_lock=AsyncMock(return_value=False),
        get_monitor=AsyncMock(return_value=False),
        get_cw_pitch=AsyncMock(return_value=600),
        get_vox_gain=AsyncMock(return_value=128),
        set_vox_gain=AsyncMock(),
        get_anti_vox_gain=AsyncMock(return_value=128),
        set_anti_vox_gain=AsyncMock(),
        get_monitor_gain=AsyncMock(return_value=128),
        get_pbt_inner=AsyncMock(return_value=128),
        set_pbt_inner=AsyncMock(),
        get_pbt_outer=AsyncMock(return_value=128),
        set_pbt_outer=AsyncMock(),
        get_scope_receiver=AsyncMock(return_value=0),
        set_scope_receiver=AsyncMock(),
        get_scope_dual=AsyncMock(return_value=False),
        set_scope_dual=AsyncMock(),
        get_scope_mode=AsyncMock(return_value=0),
        set_scope_mode=AsyncMock(),
        get_scope_span=AsyncMock(return_value=0),
        set_scope_span=AsyncMock(),
        get_scope_speed=AsyncMock(return_value=0),
        set_scope_speed=AsyncMock(),
        get_scope_ref=AsyncMock(return_value=0),
        set_scope_ref=AsyncMock(),
        get_scope_hold=AsyncMock(return_value=False),
        set_scope_hold=AsyncMock(),
        # Phase 1 Protocol gap methods (#399)
        set_audio_peak_filter=AsyncMock(),
        get_audio_peak_filter=AsyncMock(return_value=0),
        set_twin_peak_filter=AsyncMock(),
        get_twin_peak_filter=AsyncMock(return_value=False),
        set_ssb_tx_bandwidth=AsyncMock(),
        get_ssb_tx_bandwidth=AsyncMock(return_value=0),
        set_manual_notch_width=AsyncMock(),
        get_manual_notch_width=AsyncMock(return_value=0),
        set_break_in_delay=AsyncMock(),
        get_break_in_delay=AsyncMock(return_value=0),
        set_vox_delay=AsyncMock(),
        get_vox_delay=AsyncMock(return_value=0),
        set_nb_depth=AsyncMock(),
        get_nb_depth=AsyncMock(return_value=0),
        set_nb_width=AsyncMock(),
        get_nb_width=AsyncMock(return_value=0),
        set_dash_ratio=AsyncMock(),
        get_dash_ratio=AsyncMock(return_value=30),
        get_key_speed=AsyncMock(return_value=20),
        set_band=AsyncMock(),
        scan_start=AsyncMock(),
        scan_stop=AsyncMock(),
        set_repeater_tone=AsyncMock(),
        get_repeater_tone=AsyncMock(return_value=False),
        set_repeater_tsql=AsyncMock(),
        get_repeater_tsql=AsyncMock(return_value=False),
        set_tone_freq=AsyncMock(),
        get_tone_freq=AsyncMock(return_value=8850),
        set_tsql_freq=AsyncMock(),
        get_tsql_freq=AsyncMock(return_value=8850),
        set_main_sub_tracking=AsyncMock(),
        get_main_sub_tracking=AsyncMock(return_value=False),
    )


class _QueueRecorder:
    def __init__(self) -> None:
        self.items: list[object] = []
        self.metadata: list[dict[str, object]] = []

    def put(
        self,
        item: object,
        *,
        future: asyncio.Future[None] | None = None,
        command_id: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        command_service: object | None = None,
        **dispatch_currency: object,
    ) -> None:
        self.items.append(item)
        self.metadata.append(
            {
                "future": future,
                "command_id": command_id,
                "source": source,
                "session_id": session_id,
                "command_service": command_service,
                **dispatch_currency,
            }
        )

    def put_ordered(self, item: object, **metadata: object) -> None:
        self.put(item, **metadata)

    def capture_connection_generation(self) -> object:
        return "test-connection"


class _AttenuatorIngressRadio:
    def __init__(
        self,
        *,
        model: str = "IC-7610",
        projection: object = None,
        admitted_receiver: int | None = 0,
    ) -> None:
        self.profile = resolve_radio_profile(model=model)
        self.model = self.profile.model
        self.capabilities = set(self.profile.capabilities)
        self.projection_calls: list[int] = []
        self.support_calls: list[tuple[str, int | None]] = []
        self._projection = projection if projection is not None else (lambda db: db)
        self._admitted_receiver = admitted_receiver

    def supports_command(self, command: str, *, receiver: int | None = None) -> bool:
        self.support_calls.append((command, receiver))
        return receiver == self._admitted_receiver

    def project_attenuator_observation_value(self, db: int) -> int:
        self.projection_calls.append(db)
        return self._projection(db)


class _Ftx1NotchDomainRadio:
    """Radio double with the FTX-1 manual-notch domain, validating like the backend.

    The ``ControlDomainCapable`` surface delegates to a real
    ``YaesuCatRadio`` built from the shipping ``ftx1`` profile, and
    ``set_notch_filter`` validates the raw position against that same
    published domain before recording the call — the check
    ``YaesuCatRadio.set_manual_notch_freq`` performs at its entry.
    """

    def __init__(self) -> None:
        self._ftx1 = YaesuCatRadio("/dev/null", profile="ftx1")
        self.profile = self._ftx1.profile
        self.capabilities = set(self.profile.capabilities)
        self.notch_calls: list[int] = []

    def supports_command(self, command: str, *, receiver: int | None = None) -> bool:
        return receiver in (None, 0)

    def snap_control_display(self, control: str, display: str) -> int | None:
        return self._ftx1.snap_control_display(control, display)

    def decode_control_raw(self, control: str, raw: int) -> str | None:
        return self._ftx1.decode_control_raw(control, raw)

    def control_display_bounds(self, control: str) -> tuple[str, str] | None:
        return self._ftx1.control_display_bounds(control)

    async def set_notch_filter(self, level: int, receiver: int = 0) -> None:
        validate_control_raw_value(
            self._ftx1.profile.controls, "manual_notch_freq", level
        )
        self.notch_calls.append(level)


def _assert_canonical_level_intent(
    command: object,
    *,
    name: str,
    level: int,
    receiver: int,
) -> None:
    field = {
        "set_af_level": "af_level",
        "set_rf_gain": "rf_gain",
        "set_sql": "squelch",
        "set_squelch": "squelch",
    }[name]
    canonical_name = "set_squelch" if name == "set_sql" else name
    assert isinstance(command, CommandIntent)
    assert command.name == canonical_name
    assert command.params[field] == level
    assert type(command.params[field]) is int
    assert command.params["receiver"] == receiver


def _control_handler(
    ws: object | None = None,
    radio: object | None = None,
    server: object | None = None,
    session_id: str | None = None,
    ptt: bool | None = None,
) -> ControlHandler:
    if ws is None:
        ws = SimpleNamespace(
            outbound_progress=0, send_text=AsyncMock(), recv=AsyncMock()
        )
    if ptt is not None and server is None:
        store = StateStore()
        store.apply(
            Observation(
                path=FieldPath.global_("tx_state", "ptt"),
                value=ptt,
                source=SourceMetadata("poll_response", "test", "fake", "test"),
                timestamp_monotonic=time.monotonic(),
                max_age=1.0,
            )
        )
        server = SimpleNamespace(command_state_store=store, command_queue=None)
    elif server is not None and not hasattr(server, "command_state_store"):
        server.command_state_store = StateStore()
    return ControlHandler(
        ws,
        radio,
        "9.9.9",
        "IC-7610",
        server=server,
        session_id=session_id,
        managed_tx_authority=(
            None if server is None else vars(server).get("managed_tx_authority")
        ),
    )


@pytest.mark.asyncio
async def test_enqueue_command_speak_requires_declared_speech_capability() -> None:
    queue = _QueueRecorder()
    radio = _capable_radio()
    radio.capabilities = set()
    radio.profile = resolve_radio_profile(model="FTX-1")
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    with pytest.raises(ValueError, match="missing capability: speech"):
        await handler._enqueue_command("speak", {})

    assert queue.items == []


@pytest.mark.asyncio
async def test_enqueue_command_speak_enqueues_for_declared_speech_profile() -> None:
    queue = _QueueRecorder()
    radio = _capable_radio()
    radio.capabilities = set()
    radio.profile = resolve_radio_profile(model="IC-7610")
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    result = await handler._enqueue_command("speak", {})

    assert result == {"mode": 0}
    assert len(queue.items) == 1
    assert queue.items == [Speak(mode=0)]


@pytest.mark.asyncio
async def test_handle_command_set_data_mode_enqueues_numeric_mode() -> None:
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)

    result = await handler._enqueue_command("set_data_mode", {"mode": 3, "receiver": 1})

    assert result == {"mode": 3, "receiver": 1}
    assert isinstance(queue.items[-1], SetDataMode)
    assert queue.items[-1].mode == 3
    assert queue.items[-1].receiver == 1


def _scope_frame() -> ScopeFrame:
    return ScopeFrame(
        receiver=0,
        mode=0,
        start_freq_hz=14_000_000,
        end_freq_hz=14_350_000,
        pixels=b"\x01\x02\x03",
        out_of_range=False,
    )


@pytest.mark.parametrize(
    ("name", "params", "expected_type", "expected_attrs", "expected_result"),
    [
        ("set_band", {"band": 3}, SetBand, {"band": 3}, {"band": 3}),
        (
            "set_freq",
            {"freq": 7_074_000, "receiver": 1},
            SetFreq,
            {"freq": 7_074_000, "receiver": 1},
            {"freq": 7_074_000, "receiver": 1},
        ),
        (
            "set_mode",
            {"mode": "LSB", "receiver": 1},
            SetMode,
            {"mode": "LSB", "filter_width": None, "receiver": 1},
            {"mode": "LSB", "receiver": 1},
        ),
        # MOR-495: an explicit ``filter`` param is threaded onto
        # SetMode.filter_width so the wire emits the 2-byte 0x06 form and the
        # radio recalls the destination mode's filter instead of its default.
        (
            "set_mode",
            {"mode": "USB", "filter": 1, "receiver": 0},
            SetMode,
            {"mode": "USB", "filter_width": 1, "receiver": 0},
            {"mode": "USB", "filter": 1, "receiver": 0},
        ),
        (
            "set_filter",
            {"filter": "FIL3", "receiver": 1},
            SetFilter,
            {"filter_num": 3, "receiver": 1},
            {"filter": "FIL3", "receiver": 1},
        ),
        (
            "set_filter",
            {"filter": "WIDE"},
            SetFilter,
            {"filter_num": 1, "receiver": 0},
            {"filter": "WIDE", "receiver": 0},
        ),
        (
            "set_filter_width",
            {"width": 1500, "receiver": 1},
            SetFilterWidth,
            {"width": 1500, "receiver": 1},
            {"width": 1500, "receiver": 1},
        ),
        (
            "set_filter_shape",
            {"shape": 1, "receiver": 1},
            SetFilterShape,
            {"shape": 1, "receiver": 1},
            {"shape": 1, "receiver": 1},
        ),
        (
            # MOR-1579: set_rf_power's wire contract is a normalized 0.0-1.0
            # float (frontend ValueControl min=0/max=1/step=0.01) — 0.4 is
            # in-domain and must convert to the raw 0-255 scale (round(0.4 *
            # 255) == 102), not pass through unchanged.
            "set_rf_power",
            {"level": 0.4},
            SetPower,
            {"level": 102, "unit": "raw_255"},
            {"level": 102, "admitted_level": 0.4},
        ),
        (
            # MOR-1579: set_rf_gain's wire contract is already the raw
            # 0-255 scale (frontend sends integers directly, PR #2491) —
            # 77 must pass through unchanged.
            "set_rf_gain",
            {"level": 77, "receiver": 1},
            CommandIntent,
            {"rf_gain": 77, "receiver": 1},
            {"level": 77, "receiver": 1},
        ),
        (
            # MOR-1579: set_af_level's wire contract is a normalized 0.0-1.0
            # float (radio-intents.ts declares 'normalized') — 0.6 is
            # in-domain and must convert to the raw 0-255 scale (round(0.6 *
            # 255) == 153), not pass through unchanged.
            "set_af_level",
            {"level": 0.6, "receiver": 1},
            CommandIntent,
            {"af_level": 153, "receiver": 1},
            {"level": 153, "receiver": 1, "admitted_level": 0.6},
        ),
        (
            "set_sql",
            {"level": 55, "receiver": 1},
            CommandIntent,
            {"squelch": 55, "receiver": 1},
            {"level": 55, "receiver": 1},
        ),
        (
            "set_nb",
            {"on": True, "receiver": 1},
            SetNB,
            {"on": True, "receiver": 1},
            {"on": True, "receiver": 1},
        ),
        (
            "set_nr",
            {"on": True, "receiver": 1},
            SetNR,
            {"on": True, "receiver": 1},
            {"on": True, "receiver": 1},
        ),
        (
            "set_nr_level",
            {"level": 42, "receiver": 1},
            SetNRLevel,
            {"level": 42, "receiver": 1},
            {"level": 42, "receiver": 1},
        ),
        (
            "set_nb_level",
            {"level": 17, "receiver": 1},
            SetNBLevel,
            {"level": 17, "receiver": 1},
            {"level": 17, "receiver": 1},
        ),
        (
            "set_auto_notch",
            {"on": True, "receiver": 1},
            SetAutoNotch,
            {"on": True, "receiver": 1},
            {"on": True, "receiver": 1},
        ),
        (
            "set_manual_notch",
            {"on": False, "receiver": 1},
            SetManualNotch,
            {"on": False, "receiver": 1},
            {"on": False, "receiver": 1},
        ),
        (
            "set_notch_filter",
            {"value": 91, "receiver": 1},
            SetNotchFilter,
            {"level": 91, "receiver": 1},
            {"value": 91, "receiver": 1},
        ),
        (
            "set_digisel",
            {"on": True, "receiver": 1},
            SetDigiSel,
            {"on": True, "receiver": 1},
            {"on": True, "receiver": 1},
        ),
        (
            "set_ip_plus",
            {"on": True, "receiver": 1},
            SetIpPlus,
            {"on": True, "receiver": 1},
            {"on": True, "receiver": 1},
        ),
        (
            "set_att",
            {"db": 12, "receiver": 1},
            CommandIntent,
            {"db": 12, "att": 12, "receiver": 1},
            {"db": 12, "receiver": 1},
        ),
        (
            "set_attenuator",
            {"db": 12, "receiver": 1},
            CommandIntent,
            {"db": 12, "att": 12, "receiver": 1},
            {"db": 12, "receiver": 1},
        ),
        (
            "set_preamp",
            {"level": 2, "receiver": 1},
            SetPreamp,
            {"level": 2, "receiver": 1},
            {"level": 2, "receiver": 1},
        ),
        (
            "set_pbt_inner",
            {"value": 150, "receiver": 1},
            SetPbtInner,
            {"level": 150, "receiver": 1},
            {"value": 150, "receiver": 1},
        ),
        (
            "set_pbt_outer",
            {"value": 200, "receiver": 1},
            SetPbtOuter,
            {"level": 200, "receiver": 1},
            {"value": 200, "receiver": 1},
        ),
        (
            "set_cw_pitch",
            {"value": 600},
            SetCwPitch,
            {"value": 600},
            {"value": 600},
        ),
        (
            "set_key_speed",
            {"speed": 24},
            SetKeySpeed,
            {"speed": 24},
            {"speed": 24},
        ),
        (
            "set_break_in",
            {"mode": 1},
            SetBreakIn,
            {"mode": 1},
            {"mode": 1},
        ),
        (
            "set_mic_gain",
            {"level": 123},
            SetMicGain,
            {"level": 123},
            {"level": 123},
        ),
        ("set_vox", {"on": True}, SetVox, {"on": True}, {"on": True}),
        (
            "set_compressor_level",
            {"level": 88},
            SetCompressorLevel,
            {"level": 88},
            {"level": 88},
        ),
        (
            "set_monitor",
            {"on": True},
            SetMonitor,
            {"on": True},
            {"on": True},
        ),
        (
            "set_monitor_gain",
            {"level": 55},
            SetMonitorGain,
            {"level": 55},
            {"level": 55},
        ),
        (
            "set_dial_lock",
            {"on": True},
            SetDialLock,
            {"on": True},
            {"on": True},
        ),
        (
            "set_agc_time_constant",
            {"value": 9, "receiver": 1},
            SetAgcTimeConstant,
            {"value": 9, "receiver": 1},
            {"value": 9, "receiver": 1},
        ),
        (
            "set_agc",
            {"mode": 2, "receiver": 1},
            SetAgc,
            {"mode": 2, "receiver": 1},
            {"mode": 2, "receiver": 1},
        ),
        (
            "set_rit_status",
            {"on": True},
            SetRitStatus,
            {"on": True},
            {"on": True},
        ),
        (
            "set_rit_status",
            {"on": False},
            SetRitStatus,
            {"on": False},
            {"on": False},
        ),
        (
            "set_rit_tx_status",
            {"on": True},
            SetRitTxStatus,
            {"on": True},
            {"on": True},
        ),
        (
            "set_rit_tx_status",
            {"on": False},
            SetRitTxStatus,
            {"on": False},
            {"on": False},
        ),
        (
            "set_rit_frequency",
            {"freq": 150},
            SetRitFrequency,
            {"freq": 150},
            {"freq": 150},
        ),
        (
            "set_rit_frequency",
            {"freq": -200},
            SetRitFrequency,
            {"freq": -200},
            {"freq": -200},
        ),
        ("set_split", {"on": True}, SetSplit, {"on": True}, {"on": True}),
        ("set_split", {"on": False}, SetSplit, {"on": False}, {"on": False}),
        ("set_vfo", {"vfo": "SUB"}, SelectVfo, {"vfo": "SUB"}, {"vfo": "SUB"}),
        ("vfo_swap", {}, VfoSwap, {}, {}),
        ("vfo_equalize", {}, VfoEqualize, {}, {}),
        (
            "switch_scope_receiver",
            {"receiver": 1},
            SwitchScopeReceiver,
            {"receiver": 1},
            {"receiver": 1},
        ),
        ("set_dual_watch", {"on": True}, SetDualWatch, {"on": True}, {"on": True}),
        ("set_dual_watch", {"on": False}, SetDualWatch, {"on": False}, {"on": False}),
        ("quick_dualwatch", {}, QuickDwTrigger, {}, {}),
        ("quick_split", {}, QuickSplitTrigger, {}, {}),
        ("set_compressor", {"on": True}, SetCompressor, {"on": True}, {"on": True}),
        ("set_scope_edge", {"edge": 2}, SetScopeEdge, {"edge": 2}, {"edge": 2}),
        (
            "set_scope_vbw",
            {"narrow": True},
            SetScopeVbw,
            {"narrow": True},
            {"narrow": True},
        ),
        (
            "set_scope_vbw",
            {"narrow": False},
            SetScopeVbw,
            {"narrow": False},
            {"narrow": False},
        ),
        ("set_scope_rbw", {"rbw": 1}, SetScopeRbw, {"rbw": 1}, {"rbw": 1}),
        ("set_scope_rbw", {"rbw": 2}, SetScopeRbw, {"rbw": 2}, {"rbw": 2}),
    ],
)
async def test_enqueue_command_variants(
    name: str,
    params: dict[str, object],
    expected_type: type,
    expected_attrs: dict[str, object],
    expected_result: dict[str, object],
) -> None:
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)
    result = await handler._enqueue_command(name, params)
    assert result == expected_result
    assert len(queue.items) == 1
    cmd = queue.items[0]
    if expected_type is CommandIntent:
        if name in ("set_att", "set_attenuator"):
            assert cmd.name == "set_att"
            for key, value in expected_attrs.items():
                assert cmd.params[key] == value
            assert cmd.target == FieldPath.receiver(
                str(expected_attrs["receiver"]), "operator_controls", "att"
            )
            return
        field = {
            "set_af_level": "af_level",
            "set_rf_gain": "rf_gain",
            "set_sql": "squelch",
        }[name]
        _assert_canonical_level_intent(
            cmd,
            name=name,
            level=expected_attrs[field],
            receiver=expected_attrs["receiver"],
        )
        return
    assert isinstance(cmd, expected_type)
    for key, value in expected_attrs.items():
        assert getattr(cmd, key) == value


# ---------------------------------------------------------------------------
# MOR-3694: set_scope_ref refuses (never clamps) a REF outside the active
# profile's declared [scope] range. The check must live at the handler: the
# command queue acks immediately and the encoder's ValueError fires later
# inside the poller task, where no client ever sees it.
# ---------------------------------------------------------------------------


def _scope_ref_radio(profile: object) -> SimpleNamespace:
    return SimpleNamespace(
        capabilities={"scope"},
        profile=profile,
        model=getattr(profile, "model", "fixture"),
    )


@pytest.mark.asyncio
async def test_set_scope_ref_accepts_the_declared_ic705_minimum() -> None:
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(
        radio=_scope_ref_radio(resolve_radio_profile(model="IC-705")), server=server
    )
    result = await handler._enqueue_command("set_scope_ref", {"ref": -20})
    assert result == {"ref": -20}
    assert queue.items == [SetScopeRef(-20)]


@pytest.mark.asyncio
async def test_set_scope_ref_refuses_below_the_declared_ic705_range() -> None:
    """The owner's bug: -/+ stepping sent -22 to the IC-705 four times."""
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(
        radio=_scope_ref_radio(resolve_radio_profile(model="IC-705")), server=server
    )
    with pytest.raises(ValueError, match=r"-22"):
        await handler._enqueue_command("set_scope_ref", {"ref": -22})
    assert queue.items == []


@pytest.mark.asyncio
async def test_set_scope_ref_refuses_when_profile_declares_no_range() -> None:
    """Fail closed: no declared range means no REF write at all (the same
    refusal the frontend's disabled -/+ keys produce), never a fallback
    range."""
    profile = replace(
        resolve_radio_profile(model="IC-705"),
        scope_ref_min_db=None,
        scope_ref_max_db=None,
        scope_ref_step_db=None,
    )
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_scope_ref_radio(profile), server=server)
    with pytest.raises(ValueError, match="declares no scope reference range"):
        await handler._enqueue_command("set_scope_ref", {"ref": 0})
    assert queue.items == []


def _ftx1_width_default_radio() -> SimpleNamespace:
    """Radio double whose profile declares the radio-default width code."""
    radio = _capable_radio()
    radio.profile = resolve_radio_profile(model="FTX-1")
    radio.capabilities = set(radio.profile.capabilities)
    return radio


@pytest.mark.asyncio
async def test_enqueue_reset_filter_width_enqueues_for_declared_profile() -> None:
    """MOR-2535: ``reset_filter_width {receiver}`` queues a ResetFilterWidth
    and answers with the receiver only — no ``admitted_width`` (the radio
    resolves its own default; there is no target to admit)."""
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_ftx1_width_default_radio(),
        server=SimpleNamespace(command_queue=queue),
    )

    result = await handler._enqueue_command("reset_filter_width", {"receiver": 1})

    assert result == {"receiver": 1}
    assert len(queue.items) == 1
    cmd = queue.items[0]
    assert isinstance(cmd, ResetFilterWidth)
    assert cmd.receiver == 1


@pytest.mark.asyncio
async def test_enqueue_reset_filter_width_defaults_to_main_receiver() -> None:
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_ftx1_width_default_radio(),
        server=SimpleNamespace(command_queue=queue),
    )

    result = await handler._enqueue_command("reset_filter_width", {})

    assert result == {"receiver": 0}
    assert isinstance(queue.items[0], ResetFilterWidth)


@pytest.mark.asyncio
async def test_enqueue_reset_filter_width_requires_the_derived_capability() -> None:
    """Without the profile-declared radio-default code there is no reset —
    the IC-7610 double refuses before anything is queued."""
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    with pytest.raises(
        ValueError, match="missing capability: filter_width_radio_default"
    ):
        await handler._enqueue_command("reset_filter_width", {})

    assert queue.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"receiver": "bogus"},
        {"receiver": True},
        {"receiver": 0.5},
        {"receiver": "1"},
        {"receiver": 5},
    ],
    ids=[
        "non-integer receiver",
        "boolean receiver",
        "float receiver",
        "numeric-string receiver",
        "receiver out of range",
    ],
)
async def test_enqueue_reset_filter_width_rejects_junk_params(
    params: dict[str, object],
) -> None:
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_ftx1_width_default_radio(),
        server=SimpleNamespace(command_queue=queue),
    )

    with pytest.raises((ValueError, TypeError)):
        await handler._enqueue_command("reset_filter_width", params)

    assert queue.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params", "expected_db"),
    [
        ("set_att", {"level": 20, "db": 3, "receiver": 0}, 20),
        ("set_attenuator", {"db": 6, "receiver": 0}, 6),
        ("set_att", {"level": 3, "receiver": 0}, 3),
        ("set_attenuator", {"receiver": 0}, 0),
        ("set_att", {"value": 99, "receiver": 0}, 0),
    ],
    ids=("level-wins", "db-only", "level-only", "missing-defaults-zero", "value-only"),
)
async def test_att_web_aliases_bind_one_canonical_intent(
    name: str, params: dict[str, object], expected_db: int
) -> None:
    queue = _QueueRecorder()
    radio = _AttenuatorIngressRadio()
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    result = await handler._enqueue_command(name, params)

    assert result == {"db": expected_db, "receiver": 0}
    assert len(queue.items) == 1
    intent = queue.items[0]
    assert isinstance(intent, CommandIntent)
    assert intent.name == "set_att"
    assert intent.params["db"] == expected_db
    assert intent.params["att"] == expected_db
    assert intent.params["receiver"] == 0
    assert intent.target == FieldPath.receiver("0", "operator_controls", "att")
    assert radio.projection_calls == [expected_db]
    assert radio.support_calls == [("set_attenuator_level", 0)]
    assert queue.metadata[0]["future"] is None


@pytest.mark.asyncio
async def test_att_web_projection_uses_provider_native_expectation() -> None:
    queue = _QueueRecorder()
    radio = _AttenuatorIngressRadio(model="FTX-1", projection=lambda db: int(db > 0))
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    result = await handler._enqueue_command("set_attenuator", {"db": 20})

    assert result == {"db": 20, "receiver": 0}
    intent = queue.items[0]
    assert isinstance(intent, CommandIntent)
    assert intent.params["db"] == 20
    assert intent.params["att"] == 1
    assert type(intent.params["att"]) is int
    assert radio.projection_calls == [20]
    service = handler._command_service  # noqa: SLF001
    session_id = intent.params.get("session_id")
    assert intent.source == "websocket"
    assert isinstance(session_id, str)
    overlays = service.pending_overlays(
        source=intent.source,
        session_id=session_id,
        command_id=intent.id,
        path=intent.target,
    )
    expectations = service.readback_expectations(
        source=intent.source,
        session_id=session_id,
        command_id=intent.id,
    )
    assert len(overlays) == 1
    assert len(expectations) == 1
    for item in (*overlays, *expectations):
        assert item.source == intent.source
        assert item.session_id == session_id
        assert item.command_id == intent.id
        assert item.path == intent.target
        assert type(item.value) is int
        assert item.value == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projection",
    [None, lambda db: True, lambda db: 1.0],
    ids=("missing", "bool-result", "float-result"),
)
async def test_att_web_refuses_missing_or_non_integer_projection(
    projection: object,
) -> None:
    queue = _QueueRecorder()
    radio = _AttenuatorIngressRadio(projection=projection)
    if projection is None:
        radio.project_attenuator_observation_value = None
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    with pytest.raises(CommandError):
        await handler._enqueue_command("set_att", {"db": 20})

    assert queue.items == []
    assert handler._command_service.lifecycle_events() == ()  # noqa: SLF001


@pytest.mark.asyncio
async def test_att_web_explicit_none_receiver_fails_before_enqueue() -> None:
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_AttenuatorIngressRadio(), server=SimpleNamespace(command_queue=queue)
    )

    with pytest.raises(ValueError, match="receiver"):
        await handler._enqueue_command("set_att", {"db": 20, "receiver": None})

    assert queue.items == []


@pytest.mark.asyncio
async def test_att_web_sub_refusal_happens_before_queue_effects() -> None:
    queue = _QueueRecorder()
    radio = _AttenuatorIngressRadio(model="FTX-1", admitted_receiver=0)
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    with pytest.raises(CommandUnsupportedError):
        await handler._enqueue_command("set_att", {"db": 20, "receiver": 1})

    assert queue.items == []
    assert radio.projection_calls == []
    assert radio.support_calls == [("set_attenuator_level", 1)]
    assert handler._command_service.lifecycle_events() == ()  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 128, 255])
async def test_enqueue_manual_notch_position_without_domain_follows_raw_wire_contract(
    value: int,
) -> None:
    """A radio publishing no manual-notch domain takes raw 0-255 integers.

    The documented wire contract shared with ``set_rf_gain`` and
    ``set_sql`` (``command_dispatch._raw_int_level_from_param``)
    admits these positions unchanged.
    """
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    result = await handler._enqueue_command(
        "set_notch_filter", {"value": value, "receiver": 1}
    )

    assert result == {"value": value, "receiver": 1}
    assert queue.items == [SetNotchFilter(value, receiver=1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-1, 256])
async def test_websocket_manual_notch_position_off_wire_contract_rejected_before_enqueue(
    value: int,
) -> None:
    """Domain-less out-of-range positions fail on the WebSocket ingress path.

    The raw 0-255 integer wire contract refuses them before anything is
    queued, matching the behaviour on origin/main.
    """
    queue = _QueueRecorder()
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler = _control_handler(
        ws=ws,
        radio=_capable_radio(),
        server=SimpleNamespace(command_queue=queue),
    )

    await handler._dispatch_command(
        "notch-position", "set_notch_filter", {"value": value}
    )

    response = decode_json(ws.send_text.await_args.args[0])
    assert response == {
        "type": "response",
        "id": "notch-position",
        "ok": False,
        "error": "command_failed",
        "message": f"level {value!r} is out of the raw 0-255 domain",
    }
    assert queue.items == []


@pytest.mark.asyncio
async def test_enqueue_manual_notch_position_ftx1_domain_top_accepted() -> None:
    """The FTX-1 domain's top raw position queues (MOR-2474)."""
    queue = _QueueRecorder()
    radio = _Ftx1NotchDomainRadio()
    handler = _control_handler(radio=radio, server=SimpleNamespace(command_queue=queue))

    result = await handler._enqueue_command(
        "set_notch_filter", {"value": 320, "receiver": 0}
    )

    assert result == {"value": 320, "receiver": 0}
    assert queue.items == [SetNotchFilter(320, receiver=0)]
    await radio.set_notch_filter(320)
    assert radio.notch_calls == [320]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 321])
async def test_websocket_manual_notch_position_off_ftx1_domain_rejected_before_enqueue(
    value: int,
) -> None:
    """Off-domain FTX-1 positions fail on the WebSocket ingress path."""
    queue = _QueueRecorder()
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    radio = _Ftx1NotchDomainRadio()
    handler = _control_handler(
        ws=ws,
        radio=radio,
        server=SimpleNamespace(command_queue=queue),
    )

    await handler._dispatch_command(
        "notch-position", "set_notch_filter", {"value": value}
    )

    response = decode_json(ws.send_text.await_args.args[0])
    assert response == {
        "type": "response",
        "id": "notch-position",
        "ok": False,
        "error": "command_failed",
        "message": (
            "manual_notch_freq value "
            f"{value} is outside the radio's published manual_notch_freq domain"
        ),
    }
    assert queue.items == []
    assert radio.notch_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "control", "param", "off_domain"),
    [
        ("set_if_shift", "if_shift", "offset", 30),
        ("set_cw_pitch", "cw_pitch", "value", 305),
        ("set_nr_level", "nr_level", "level", 11),
        ("set_nb_level", "nb_level", "level", 11),
        ("set_rit_frequency", "rit", "freq", 10000),
    ],
)
async def test_enqueue_ftx1_off_domain_control_rejected_before_enqueue(
    name: str, control: str, param: str, off_domain: int
) -> None:
    """FTX-1 controls with a published ``reject`` domain refuse off-domain values.

    MOR-2510: every command in the published-domain table gets the
    manual-notch ingress check, so a value the radio path would drop is
    refused before it reaches the queue instead of being ACKed.
    """
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_Ftx1NotchDomainRadio(),
        server=SimpleNamespace(command_queue=queue),
    )

    with pytest.raises(ValueError) as excinfo:
        await handler._enqueue_command(name, {param: off_domain, "receiver": 0})

    message = str(excinfo.value)
    assert control in message
    assert "domain" in message
    assert queue.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "param", "accepted"),
    [
        ("set_if_shift", "offset", -1200),
        ("set_if_shift", "offset", 40),
        ("set_cw_pitch", "value", 300),
        ("set_cw_pitch", "value", 1000),
        ("set_nr_level", "level", 0),
        ("set_nr_level", "level", 10),
        ("set_nb_level", "level", 0),
        ("set_nb_level", "level", 10),
        ("set_rit_frequency", "freq", -9999),
        ("set_rit_frequency", "freq", 9999),
    ],
)
async def test_enqueue_ftx1_in_domain_control_accepted(
    name: str, param: str, accepted: int
) -> None:
    """In-domain FTX-1 positions still queue unchanged (MOR-2510)."""
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_Ftx1NotchDomainRadio(),
        server=SimpleNamespace(command_queue=queue),
    )

    result = await handler._enqueue_command(name, {param: accepted, "receiver": 0})

    assert result[param] == accepted
    assert len(queue.items) == 1


@pytest.mark.asyncio
async def test_enqueue_icom_off_domain_cw_pitch_rejected_before_enqueue() -> None:
    """A non-ControlDomainCapable Icom refuses off its legacy ``cw_pitch`` band.

    IC-7610 declares ``[controls.cw_pitch]`` as a legacy rational band
    (300-900 Hz, MOR-1883); the same ingress check refuses 950 instead of
    queueing it (MOR-2510).
    """
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    with pytest.raises(ValueError) as excinfo:
        await handler._enqueue_command("set_cw_pitch", {"value": 950})

    assert "cw_pitch" in str(excinfo.value)
    assert queue.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("freq", [-10000, 10000])
async def test_enqueue_icom_off_domain_rit_frequency_rejected_before_enqueue(
    freq: int,
) -> None:
    """An Icom RC control with a published ``reject`` domain refuses too.

    Every shipped Icom profile declares ``[controls.rit]`` as a normalized
    ``reject`` domain (-9999..9999 Hz); the ingress check refuses an
    off-domain clarifier offset before it reaches the queue (MOR-2510).
    """
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    with pytest.raises(ValueError) as excinfo:
        await handler._enqueue_command("set_rit_frequency", {"freq": freq})

    assert "rit" in str(excinfo.value)
    assert queue.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("freq", [-9999, 9999])
async def test_enqueue_icom_in_domain_rit_frequency_boundary_accepted(
    freq: int,
) -> None:
    """The Icom ``rit`` domain's closed boundaries still queue (MOR-2510)."""
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    result = await handler._enqueue_command("set_rit_frequency", {"freq": freq})

    assert result == {"freq": freq}
    assert len(queue.items) == 1


@pytest.mark.asyncio
async def test_enqueue_icom_nb_level_without_reject_domain_is_not_domain_checked() -> (
    None
):
    """A control with a display band but no quantization is a no-op.

    IC-7610 ``[controls.nb_level]`` declares only ``raw_min``/``raw_max``;
    it carries no ``quantization = "reject"``, so the ingress check leaves
    ``set_nb_level`` at today's behaviour (MOR-2510).
    """
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    result = await handler._enqueue_command(
        "set_nb_level", {"level": 42, "receiver": 0}
    )

    assert result == {"level": 42, "receiver": 0}
    assert len(queue.items) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "param", "value"),
    [("set_nr_level", "level", 42), ("set_pbt_inner", "value", 5000)],
)
async def test_enqueue_display_only_control_without_quantization_is_not_domain_checked(
    name: str, param: str, value: int
) -> None:
    """Display-only entries without ``quantization`` are skipped by design.

    IC-7610 ``[controls.nr_level]`` (display 0-15) and ``[controls.pbt_inner]``
    (display -1200..1200) publish a display band but no quantization, so the
    ingress check deliberately does not validate them (MOR-2510).
    """
    queue = _QueueRecorder()
    handler = _control_handler(
        radio=_capable_radio(), server=SimpleNamespace(command_queue=queue)
    )

    result = await handler._enqueue_command(name, {param: value, "receiver": 0})

    assert result[param] == value
    assert len(queue.items) == 1


async def test_enqueue_set_rf_power_yaesu_tags_watts_unit() -> None:
    """Yaesu CAT backend → SetPower(unit='watts'); Icom default → 'raw_255'.

    The handler now reads ``radio.native_power_unit`` (the Capability
    Protocol property added in epic #1322) instead of the legacy
    ``backend_id == "yaesu_cat"`` discriminator.

    MOR-1579: ``level`` is type-dispatched, not magnitude-dispatched. An
    int is the documented raw/watts value and passes through unchanged
    regardless of unit (``level=50`` on a watts radio means 50 W — the
    HTTP/WS command catalog's documented contract, and also what the
    pre-1579 magnitude heuristic coincidentally produced for any value
    ``> 1``). A float in ``[0, 1]`` is normalized, scaled to the radio's
    native wire range: ``value * profile.max_watts`` for watts radios
    (the exact inverse of
    ``backends.yaesu_cat.observations.ObservationBuilder._normalize_power_level``,
    which reports watts back as ``watts / max_watts``), or ``value *
    255`` for raw_255 radios.
    """
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)

    radio = _capable_radio()
    radio.native_power_unit = "watts"
    assert radio.profile.max_watts == 100
    handler = _control_handler(radio=radio, server=server)

    # int: documented raw/watts value, passed through unchanged.
    await handler._enqueue_command("set_rf_power", {"level": 50})
    assert isinstance(queue.items[-1], SetPower)
    assert queue.items[-1].level == 50
    assert queue.items[-1].unit == "watts"

    # float: normalized, scaled by profile.max_watts (not 255).
    await handler._enqueue_command("set_rf_power", {"level": 0.2})
    assert queue.items[-1].level == 20
    assert queue.items[-1].unit == "watts"

    queue2 = _QueueRecorder()
    server2 = SimpleNamespace(command_queue=queue2)
    radio2 = _capable_radio()
    radio2.native_power_unit = "raw_255"
    handler2 = _control_handler(radio=radio2, server=server2)

    # int: documented raw value, passed through unchanged.
    await handler2._enqueue_command("set_rf_power", {"level": 200})
    assert isinstance(queue2.items[-1], SetPower)
    assert queue2.items[-1].level == 200
    assert queue2.items[-1].unit == "raw_255"

    # float: normalized, scaled by 255 (no max_watts machinery for raw_255).
    await handler2._enqueue_command("set_rf_power", {"level": 0.8})
    assert queue2.items[-1].level == 204
    assert queue2.items[-1].unit == "raw_255"


@pytest.mark.asyncio
async def test_enqueue_set_rf_power_refused_without_daemon_set_listing() -> None:
    """``set_rf_power`` is refused at admission when the set level is unlisted.

    MOR-6177: the ``PowerControlCapable`` structural check passes for an
    external rigctld radio whose daemon never listed the set level (its
    methods all exist), so the daemon's own statement --
    ``supports_command("set_rf_power")`` -- decides, asked only of a
    provider-owned backend. The write never reaches the queue.
    """
    queue = _QueueRecorder()
    radio = _capable_radio()
    # The provider-owned markers of the external rigctld backend
    # (``ProviderOwnedStateCapable``): the daemon's statement is consulted
    # only for a backend that owns its capability contract.
    radio.has_provider_owned_state = True
    radio.provider_vfo_scheme = "single"
    radio.supports_command = MagicMock(
        side_effect=lambda command, **kwargs: command != "set_rf_power"
    )
    # Built directly: ``_control_handler`` reads the real clock on its
    # ``ptt`` branch, which the realtime guard counts against its callers.
    handler = ControlHandler(
        SimpleNamespace(outbound_progress=0, send_text=AsyncMock()),
        radio,
        "9.9.9",
        "IC-7610",
        server=SimpleNamespace(command_queue=queue, command_state_store=StateStore()),
    )

    with pytest.raises(ValueError, match="not supported"):
        await handler._enqueue_command("set_rf_power", {"level": 0.5})

    assert queue.items == []


@pytest.mark.asyncio
async def test_enqueue_set_rf_power_native_radio_never_asks_supports_command() -> None:
    """A native radio sets power even when ``supports_command`` says False.

    MOR-6177 regression: the daemon-listing refusal is meant for a
    provider-owned backend (an external rigctld) whose methods all exist
    whether or not the daemon listed the set level. A native backend's
    ``supports_command`` never promised ``set_rf_power`` (the FTX-1
    answers False there), so its admission stays the structural
    ``PowerControlCapable`` check and the write reaches the queue exactly
    as on ``origin/main``.
    """
    queue = _QueueRecorder()
    radio = _capable_radio()
    radio.supports_command = MagicMock(
        side_effect=lambda command, **kwargs: command != "set_rf_power"
    )
    # Built directly: ``_control_handler`` reads the real clock on its
    # ``ptt`` branch, which the realtime guard counts against its callers.
    handler = ControlHandler(
        SimpleNamespace(outbound_progress=0, send_text=AsyncMock()),
        radio,
        "9.9.9",
        "IC-7610",
        server=SimpleNamespace(command_queue=queue, command_state_store=StateStore()),
    )

    await handler._enqueue_command("set_rf_power", {"level": 0.8})

    assert isinstance(queue.items[-1], SetPower)
    assert queue.items[-1].level == 204
    assert queue.items[-1].unit == "raw_255"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native_power_unit", "max_watts", "expected_power"),
    [
        ("raw_255", 100, [0, 128, 255]),
        ("watts", 100, [0, 50, 100]),
    ],
)
async def test_documented_normalized_wire_vectors_reach_native_effects(
    native_power_unit: str,
    max_watts: int,
    expected_power: list[int],
) -> None:
    vectors = _normalized_level_wire_vectors()
    af_vectors = [raw for raw in vectors if '"name":"set_af_level"' in raw]
    power_vectors = [raw for raw in vectors if '"name":"set_rf_power"' in raw]

    for raw, expected in zip(af_vectors, [0, 128, 255], strict=True):
        ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
        queue = _QueueRecorder()
        handler = _control_handler(
            ws=ws,
            radio=_capable_radio(),
            server=SimpleNamespace(command_queue=queue),
            session_id="normalized-wire",
        )

        await handler._handle_text(raw)  # noqa: SLF001

        response = decode_json(ws.send_text.await_args.args[0])
        assert response["ok"] is True
        _assert_canonical_level_intent(
            queue.items[-1], name="set_af_level", level=expected, receiver=0
        )
        assert "level_unit" not in queue.items[-1].params  # type: ignore[union-attr]

    for raw, expected in zip(power_vectors, expected_power, strict=True):
        ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
        queue = _QueueRecorder()
        radio = _capable_radio()
        radio.native_power_unit = native_power_unit
        radio.profile = replace(radio.profile, max_watts=max_watts)
        handler = _control_handler(
            ws=ws,
            radio=radio,
            server=SimpleNamespace(command_queue=queue),
            session_id="normalized-wire",
        )

        await handler._handle_text(raw)  # noqa: SLF001

        response = decode_json(ws.send_text.await_args.args[0])
        assert response["ok"] is True
        assert queue.items == [SetPower(expected, unit=native_power_unit)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "native_power_unit", "wire_level", "expected"),
    [
        ("set_af_level", "raw_255", "1", 1),
        ("set_af_level", "raw_255", "1.0", 255),
        ("set_rf_power", "raw_255", "1", 1),
        ("set_rf_power", "raw_255", "1.0", 255),
        ("set_power", "watts", "1", 1),
        ("set_power", "watts", "1.0", 100),
    ],
)
async def test_untagged_wire_level_type_dispatch_remains_compatible(
    name: str,
    native_power_unit: str,
    wire_level: str,
    expected: int,
) -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    queue = _QueueRecorder()
    radio = _capable_radio()
    radio.native_power_unit = native_power_unit
    radio.profile = replace(radio.profile, max_watts=100)
    handler = _control_handler(
        ws=ws,
        radio=radio,
        server=SimpleNamespace(command_queue=queue),
        session_id="untagged-wire",
    )
    receiver = ',"receiver":0' if name == "set_af_level" else ""
    raw = (
        f'{{"type":"cmd","name":"{name}","id":"untagged",'
        f'"params":{{"level":{wire_level}{receiver}}}}}'
    )

    await handler._handle_text(raw)  # noqa: SLF001

    response = decode_json(ws.send_text.await_args.args[0])
    assert response["ok"] is True
    if name == "set_af_level":
        _assert_canonical_level_intent(
            queue.items[-1], name=name, level=expected, receiver=0
        )
    else:
        assert queue.items == [SetPower(expected, unit=native_power_unit)]


@pytest.mark.asyncio
async def test_normalized_wire_marker_supports_power_alias_and_af_validation() -> None:
    for name, receiver in [("set_power", ""), ("set_af_level", ',"receiver":0')]:
        ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
        queue = _QueueRecorder()
        radio = _capable_radio()
        radio.native_power_unit = "watts"
        radio.profile = replace(radio.profile, max_watts=100)
        handler = _control_handler(
            ws=ws,
            radio=radio,
            server=SimpleNamespace(command_queue=queue),
            session_id="normalized-alias",
        )
        raw = (
            f'{{"type":"cmd","name":"{name}","id":"normalized-alias",'
            f'"params":{{"level":1{receiver},"level_unit":"normalized"}}}}'
        )

        await handler._handle_text(raw)  # noqa: SLF001

        response = decode_json(ws.send_text.await_args.args[0])
        assert response["ok"] is True
        if name == "set_power":
            assert queue.items == [SetPower(100, unit="watts")]
        else:
            _assert_canonical_level_intent(
                queue.items[-1], name=name, level=255, receiver=0
            )

    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    queue = _QueueRecorder()
    handler = _control_handler(
        ws=ws,
        radio=_capable_radio(),
        server=SimpleNamespace(command_queue=queue),
    )
    await handler._handle_text(  # noqa: SLF001
        '{"type":"cmd","name":"set_af_level","id":"bad-af-marker",'
        '"params":{"level":0.5,"receiver":0,"level_unit":"raw_255"}}'
    )
    assert decode_json(ws.send_text.await_args.args[0])["ok"] is False
    assert queue.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "valid_params", "invalid_params", "expected"),
    [
        (
            "set_af_level",
            {"level": 0.5, "receiver": 0, "level_unit": "normalized"},
            {"level": 1.01, "receiver": 0, "level_unit": "normalized"},
            128,
        ),
        (
            "set_rf_power",
            {"level": 0.5, "level_unit": "normalized"},
            {"level": 1.01, "level_unit": "normalized"},
            128,
        ),
    ],
)
async def test_malformed_tagged_level_cannot_displace_valid_pending_command(
    name: str,
    valid_params: dict[str, object],
    invalid_params: dict[str, object],
    expected: int,
) -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    queue = _QueueRecorder()
    radio = _capable_radio()
    handler = _control_handler(
        ws=ws,
        radio=radio,
        server=SimpleNamespace(command_queue=queue),
        session_id="normalized-pacing",
    )
    handler._CMD_MIN_INTERVAL = 10.0  # noqa: SLF001
    key = handler._coalesce_key(name, valid_params)  # noqa: SLF001
    handler._cmd_last[key] = time.monotonic()  # noqa: SLF001

    valid = {"type": "cmd", "name": name, "id": "valid-pending", "params": valid_params}
    malformed = {
        "type": "cmd",
        "name": name,
        "id": "malformed",
        "params": invalid_params,
    }

    try:
        await handler._handle_text(json.dumps(valid, separators=(",", ":")))  # noqa: SLF001
        pending_before = dict(handler._cmd_pending)  # noqa: SLF001
        last_before = dict(handler._cmd_last)  # noqa: SLF001
        coalesced_before = dict(handler._cmd_coalesced)  # noqa: SLF001
        flush_task = handler._cmd_flush_tasks[key]  # noqa: SLF001
        assert queue.items == []

        await handler._handle_text(json.dumps(malformed, separators=(",", ":")))  # noqa: SLF001

        responses = [decode_json(call.args[0]) for call in ws.send_text.await_args_list]
        assert responses == [
            {
                "type": "response",
                "id": "malformed",
                "ok": False,
                "error": "command_failed",
                "message": "normalized level must be a finite number from 0.0 to 1.0",
            }
        ]
        assert handler._cmd_pending == pending_before  # noqa: SLF001
        assert handler._cmd_last == last_before  # noqa: SLF001
        assert handler._cmd_coalesced == coalesced_before  # noqa: SLF001
        assert handler._cmd_flush_tasks[key] is flush_task  # noqa: SLF001
        assert queue.items == []
        radio.set_af_level.assert_not_awaited()
        radio.set_rf_power.assert_not_awaited()

        flush_task.cancel()
        await asyncio.gather(flush_task, return_exceptions=True)
        await handler._flush_coalesced_command(key, 0.0)  # noqa: SLF001

        responses = [decode_json(call.args[0]) for call in ws.send_text.await_args_list]
        assert [response["id"] for response in responses] == [
            "malformed",
            "valid-pending",
        ]
        assert all(
            response.get("result") != {"superseded": True} for response in responses
        )
        if name == "set_af_level":
            _assert_canonical_level_intent(
                queue.items[-1], name=name, level=expected, receiver=0
            )
        else:
            assert queue.items == [SetPower(expected, unit="raw_255")]
        radio.set_af_level.assert_not_awaited()
        radio.set_rf_power.assert_not_awaited()
    finally:
        handler._cancel_pending_command_flushes()  # noqa: SLF001
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["set_af_level", "set_rf_power", "set_power"])
@pytest.mark.parametrize(
    "params",
    [
        '{"level":false,"level_unit":"normalized"}',
        '{"level":"0.5","level_unit":"normalized"}',
        '{"level":NaN,"level_unit":"normalized"}',
        '{"level":Infinity,"level_unit":"normalized"}',
        '{"level":-Infinity,"level_unit":"normalized"}',
        '{"level":-0.01,"level_unit":"normalized"}',
        '{"level":1.01,"level_unit":"normalized"}',
        '{"level":0.5,"level_unit":"raw_255"}',
        '{"level":0.5,"level_unit":null}',
        '{"level_unit":"normalized"}',
    ],
)
async def test_normalized_wire_marker_rejects_malformed_requests(
    name: str, params: str
) -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    queue = _QueueRecorder()
    radio = _capable_radio()
    handler = _control_handler(
        ws=ws,
        radio=radio,
        server=SimpleNamespace(command_queue=queue),
        session_id="invalid-normalized-wire",
    )
    raw = f'{{"type":"cmd","name":"{name}","id":"invalid","params":{params}}}'
    pacing_before = (
        dict(handler._cmd_last),  # noqa: SLF001
        dict(handler._cmd_pending),  # noqa: SLF001
        dict(handler._cmd_flush_tasks),  # noqa: SLF001
        dict(handler._cmd_coalesced),  # noqa: SLF001
    )

    await handler._handle_text(raw)  # noqa: SLF001

    response = decode_json(ws.send_text.await_args.args[0])
    assert response["ok"] is False
    assert response["error"] == "command_failed"
    assert queue.items == []
    assert (
        handler._cmd_last,  # noqa: SLF001
        handler._cmd_pending,  # noqa: SLF001
        handler._cmd_flush_tasks,  # noqa: SLF001
        handler._cmd_coalesced,  # noqa: SLF001
    ) == pacing_before
    radio.set_af_level.assert_not_awaited()
    radio.set_rf_power.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "max_watts", "requested", "native", "expected"),
    [
        ("set_rf_power", 10, 0.25, 2, 0.2),
        ("set_power", 100, 0.5, 50, 0.5),
        ("set_rf_power", 100, 1, 1, 0.01),
        ("set_power", 200, 0.5, 100, 0.5),
    ],
)
async def test_enqueue_watts_power_uses_exact_native_pending_target(
    name: str,
    max_watts: int,
    requested: int | float,
    native: int,
    expected: float,
) -> None:
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue, command_state_store=StateStore())
    radio = _capable_radio()
    radio.native_power_unit = "watts"
    radio.profile = replace(radio.profile, max_watts=max_watts)
    handler = _control_handler(radio=radio, server=server, session_id="ws-power")

    await handler._enqueue_command(name, {"level": requested})

    assert isinstance(queue.items[-1], SetPower)
    assert queue.items[-1].level == native
    assert queue.items[-1].unit == "watts"
    [pending] = handler._command_service.pending_overlays(  # noqa: SLF001
        source="websocket",
        session_id="ws-power",
    )
    assert pending.value == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params", "expected_type", "expected_level"),
    [
        # MOR-1579: set_rf_power and set_af_level are type-dispatched — a
        # JSON *float* is the frontend's normalized 0.0-1.0 wire contract
        # (radio-intents.ts) and converts to the raw 0-255 scale.
        ("set_rf_power", {"level": 0.5}, SetPower, 128),
        ("set_af_level", {"level": 0.25, "receiver": 0}, CommandIntent, 64),
    ],
)
async def test_enqueue_normalized_level_controls_convert_to_raw_wire_scale(
    name: str,
    params: dict[str, object],
    expected_type: type,
    expected_level: int,
) -> None:
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)

    result = await handler._enqueue_command(name, params)

    assert result["level"] == expected_level
    if expected_type is CommandIntent:
        _assert_canonical_level_intent(
            queue.items[-1],
            name=name,
            level=expected_level,
            receiver=0,
        )
    else:
        assert isinstance(queue.items[-1], expected_type)
        assert queue.items[-1].level == expected_level


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params", "expected_type", "expected_level"),
    [
        # MOR-1579: set_rf_gain and set_squelch are raw-int-only — every
        # int passes through unchanged, never scaled as if normalized
        # (radio-intents.ts declares 'integer'; PR #2491 confirmed
        # set_rf_gain sends a raw integer).
        ("set_rf_gain", {"level": 128, "receiver": 0}, CommandIntent, 128),
        ("set_squelch", {"level": 191, "receiver": 0}, CommandIntent, 191),
        # MOR-1579: set_af_level is type-dispatched — a JSON *int* is the
        # documented HTTP/WS raw 0-255 contract (docs/api/command-catalog.md,
        # live-hardware validation recipe's level:35→raw 0035 example) and
        # also passes through unchanged.
        ("set_af_level", {"level": 72, "receiver": 0}, CommandIntent, 72),
    ],
)
async def test_enqueue_raw_level_controls_pass_through_unscaled(
    name: str,
    params: dict[str, object],
    expected_type: type,
    expected_level: int,
) -> None:
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)

    result = await handler._enqueue_command(name, params)

    assert result["level"] == expected_level
    if expected_type is CommandIntent:
        _assert_canonical_level_intent(
            queue.items[-1],
            name=name,
            level=expected_level,
            receiver=0,
        )
    else:
        assert isinstance(queue.items[-1], expected_type)
        assert queue.items[-1].level == expected_level


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params", "expected_type"),
    [
        ("set_rf_gain", {"level": 1, "receiver": 0}, CommandIntent),
        ("set_squelch", {"level": 1, "receiver": 0}, CommandIntent),
    ],
)
async def test_enqueue_raw_level_one_is_not_reinterpreted_as_full_scale(
    name: str,
    params: dict[str, object],
    expected_type: type,
) -> None:
    """MOR-1579 regression: the magnitude heuristic used to treat any
    level in ``[0, 1]`` as normalized, so a legitimate raw level of ``1``
    (e.g. the bottom of RF gain's 0-255 range, reachable via the keyboard
    delta/direction adjust paths) was silently reinterpreted as 100%
    normalized and driven the radio to full scale (255) instead of the
    requested raw value of 1.
    """
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)

    result = await handler._enqueue_command(name, params)

    assert result["level"] == 1
    if expected_type is CommandIntent:
        _assert_canonical_level_intent(
            queue.items[-1],
            name=name,
            level=1,
            receiver=0,
        )
    else:
        assert isinstance(queue.items[-1], expected_type)
        assert queue.items[-1].level == 1


async def test_enqueue_af_level_int_one_is_raw_but_float_one_is_full_scale() -> None:
    """MOR-1579: type dispatch, not magnitude — ``int(1)`` and ``float(1.0)``
    are the *same number* but different JSON types, and set_af_level must
    treat them differently: an int is always the documented raw 0-255
    value (``1`` stays raw ``1``, ~0.4%), a float is always normalized
    0.0-1.0 (``1.0`` is 100%, raw ``255``). No shared magnitude heuristic
    may reinterpret one as the other.
    """
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)

    result = await handler._enqueue_command("set_af_level", {"level": 1, "receiver": 0})
    assert result["level"] == 1
    _assert_canonical_level_intent(
        queue.items[-1], name="set_af_level", level=1, receiver=0
    )

    result = await handler._enqueue_command(
        "set_af_level", {"level": 1.0, "receiver": 0}
    )
    assert result["level"] == 255
    _assert_canonical_level_intent(
        queue.items[-1], name="set_af_level", level=255, receiver=0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "params"),
    [
        # set_af_level: out-of-domain for whichever type was sent.
        ("set_af_level", {"level": 1.5, "receiver": 0}),  # float outside [0, 1]
        ("set_af_level", {"level": 300, "receiver": 0}),  # int outside 0-255
        # set_rf_power: out-of-domain normalized float. (A bare int has no
        # upper bound check here — range validation for the raw/watts int
        # path is left to the downstream encoder's backstop, same as
        # set_rf_gain/set_squelch below.)
        ("set_rf_power", {"level": 1.5}),
        # set_rf_gain / set_squelch: raw-int-only — a float is *never*
        # valid, even one that looks like a plausible normalized value.
        # This is the crux of "type dispatch, never magnitude": 0.5 is
        # in-domain for a normalized reading but set_rf_gain/set_squelch
        # never accept normalized input at all.
        ("set_rf_gain", {"level": 0.5, "receiver": 0}),
        ("set_rf_gain", {"level": 300, "receiver": 0}),  # int outside 0-255
        ("set_squelch", {"level": 0.5, "receiver": 0}),
        ("set_squelch", {"level": 300, "receiver": 0}),  # int outside 0-255
    ],
)
async def test_enqueue_level_type_or_domain_violation_rejects_loudly(
    name: str,
    params: dict[str, object],
) -> None:
    """MOR-1579: a value that is either the wrong JSON type for its
    intent's wire contract, or in-type but out of domain, must raise —
    never be silently reinterpreted as the other encoding (the old
    magnitude heuristic's behavior for e.g. ``set_af_level(5)`` was to
    silently treat it as raw ``5`` ~= 2%, a silent meaning switch).
    """
    queue = _QueueRecorder()
    server = SimpleNamespace(command_queue=queue)
    handler = _control_handler(radio=_capable_radio(), server=server)

    with pytest.raises(ValueError):
        await handler._enqueue_command(name, params)


async def test_enqueue_command_errors() -> None:
    handler = _control_handler(server=None)
    with pytest.raises(RuntimeError, match="no command queue"):
        await handler._enqueue_command("set_freq", {"freq": 1})

    queue = _QueueRecorder()
    handler = _control_handler(server=SimpleNamespace(command_queue=queue))
    with pytest.raises(ValueError, match="unhandled command"):
        await handler._enqueue_command("definitely_unknown", {})

    radio = SimpleNamespace(
        capabilities={"dual_rx", "scope"},
        enable_scope=AsyncMock(),
        disable_scope=AsyncMock(),
        on_scope_data=MagicMock(),
        scope_stream=MagicMock(),
        capture_scope_frame=AsyncMock(),
        capture_scope_frames=AsyncMock(),
        get_scope_during_tx=AsyncMock(return_value=False),
        set_scope_during_tx=AsyncMock(),
        get_scope_center_type=AsyncMock(return_value=0),
        set_scope_center_type=AsyncMock(),
        get_scope_edge=AsyncMock(return_value=1),
        set_scope_edge=AsyncMock(),
        get_scope_fixed_edge=AsyncMock(),
        set_scope_fixed_edge=AsyncMock(),
        get_scope_vbw=AsyncMock(return_value=False),
        set_scope_vbw=AsyncMock(),
        get_scope_rbw=AsyncMock(return_value=0),
        set_scope_rbw=AsyncMock(),
        # ScopeCapable scope control methods
        get_scope_receiver=AsyncMock(return_value=0),
        set_scope_receiver=AsyncMock(),
        get_scope_dual=AsyncMock(return_value=False),
        set_scope_dual=AsyncMock(),
        get_scope_mode=AsyncMock(return_value=0),
        set_scope_mode=AsyncMock(),
        get_scope_span=AsyncMock(return_value=0),
        set_scope_span=AsyncMock(),
        get_scope_speed=AsyncMock(return_value=0),
        set_scope_speed=AsyncMock(),
        get_scope_ref=AsyncMock(return_value=0),
        set_scope_ref=AsyncMock(),
        get_scope_hold=AsyncMock(return_value=False),
        set_scope_hold=AsyncMock(),
        # Canonical dual-RX VFO methods (DualReceiverCapable post-#1114).
        swap_main_sub=AsyncMock(),
        equalize_main_sub=AsyncMock(),
    )
    handler = _control_handler(
        radio=radio,
        server=SimpleNamespace(command_queue=queue),
    )
    with pytest.raises(ValueError, match="receiver=2"):
        await handler._enqueue_command("set_freq", {"freq": 7_074_000, "receiver": 2})
    with pytest.raises(ValueError, match="receiver=-1"):
        await handler._enqueue_command("switch_scope_receiver", {"receiver": -1})


async def test_control_run_registers_unregisters_and_sends_hello() -> None:
    ws = SimpleNamespace(
        outbound_progress=0,
        send_text=AsyncMock(),
        recv=AsyncMock(side_effect=[(WS_OP_BINARY, b""), EOFError()]),
    )
    radio = SimpleNamespace(connected=True, radio_ready=True)
    server = SimpleNamespace(
        register_control_event_queue=MagicMock(),
        unregister_control_event_queue=MagicMock(),
    )
    handler = _control_handler(ws=ws, radio=radio, server=server)
    await handler.run()

    server.register_control_event_queue.assert_called_once()
    server.unregister_control_event_queue.assert_called_once()
    hello = decode_json(ws.send_text.await_args_list[0].args[0])
    assert hello["type"] == "hello"
    assert hello["connected"] is True
    assert hello["radio_ready"] is True


@pytest.mark.asyncio
async def test_control_run_skips_non_utf8_text_frame() -> None:
    """A text frame with invalid UTF-8 bytes is skipped, not raised (MOR-3313)."""

    class _FakeTxAuthority:
        def __init__(self) -> None:
            self.disconnects: list[str] = []

        def start_owner_disconnect(self, session_id: str) -> asyncio.Task[None]:
            self.disconnects.append(session_id)
            return asyncio.create_task(self._release())

        async def _release(self) -> None:
            return None

    class _FakeServer:
        def __init__(self, authority: _FakeTxAuthority) -> None:
            self.managed_tx_authority = authority
            self.registered = 0
            self.unregistered = 0

        def register_control_event_queue(
            self,
            queue: object,
            session_id: str | None = None,
            leaf_deltas: bool = False,
        ) -> dict[str, object]:
            self.registered += 1
            return {"type": "full", "data": {}}

        def unregister_control_event_queue(
            self, queue: object, session_id: str | None = None
        ) -> None:
            self.unregistered += 1

    ping = encode_json({"type": "ping"}).encode("utf-8")
    pong_sent = asyncio.Event()

    async def send_text(text: str) -> None:
        if decode_json(text).get("type") == "pong":
            pong_sent.set()

    frames = iter(((WS_OP_TEXT, b"\xff\xfe{"), (WS_OP_TEXT, ping)))

    async def recv() -> tuple[int, bytes]:
        frame = next(frames, None)
        if frame is not None:
            return frame
        await pong_sent.wait()
        raise EOFError

    ws = SimpleNamespace(
        outbound_progress=0,
        send_text=AsyncMock(side_effect=send_text),
        recv=recv,
    )
    radio = SimpleNamespace(connected=True, radio_ready=True)
    authority = _FakeTxAuthority()
    server = _FakeServer(authority)
    handler = _control_handler(
        ws=ws, radio=radio, server=server, session_id="test-session"
    )
    await asyncio.wait_for(handler.run(), timeout=1.0)

    sent = [decode_json(call.args[0]) for call in ws.send_text.await_args_list]
    assert {"type": "pong"} in sent
    assert server.registered == 1
    assert server.unregistered == 1
    assert authority.disconnects == ["test-session"]


async def test_control_event_sender_loop_filters_by_subscription() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler = _control_handler(ws=ws)
    task = asyncio.create_task(handler._event_sender_loop())
    try:
        await handler._event_queue.put({"type": "event", "ignored": True})
        await asyncio.sleep(0)
        assert ws.send_text.await_count == 0

        handler._subscribed_streams.add("state")
        await handler._event_queue.put({"type": "event", "state": {"freq": 1}})
        await asyncio.sleep(0)
        assert ws.send_text.await_count == 1
    finally:
        task.cancel()
        await task


async def test_handle_text_dispatches_supported_types() -> None:
    handler = _control_handler()
    handler._handle_subscribe = AsyncMock()  # type: ignore[method-assign]
    handler._handle_unsubscribe = AsyncMock()  # type: ignore[method-assign]
    handler._handle_command = AsyncMock()  # type: ignore[method-assign]

    await handler._handle_text(encode_json({"type": "subscribe"}))
    await handler._handle_text(encode_json({"type": "unsubscribe"}))
    await handler._handle_text(encode_json({"type": "cmd"}))
    await handler._handle_text("not-json")
    await handler._handle_text(encode_json({"type": "unknown"}))

    handler._handle_subscribe.assert_awaited_once()
    handler._handle_unsubscribe.assert_awaited_once()
    handler._handle_command.assert_awaited_once()


async def test_subscribe_unsubscribe_and_subscribed_streams_property() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler = _control_handler(ws=ws)
    await handler._handle_subscribe({"streams": ["state", 1, "meters"]})
    assert handler.subscribed_streams == frozenset({"state", "1", "meters"})

    await handler._handle_unsubscribe({"streams": ["1"]})
    assert handler.subscribed_streams == frozenset({"state", "meters"})

    await handler._handle_subscribe({"streams": "not-a-list"})
    await handler._handle_unsubscribe({"streams": "not-a-list"})

    # MOR-6805: the client has the full state since it connected; an events-only
    # subscription does not send it again.
    sent = ws.send_text.await_count
    await handler._handle_subscribe({"streams": ["events"]})
    assert "events" in handler.subscribed_streams
    assert ws.send_text.await_count == sent
    await handler._handle_subscribe({"streams": ["state", "events"]})
    assert ws.send_text.await_count == sent + 1


async def test_send_state_snapshot_uses_canonical_envelope() -> None:
    # With a server attached (production), the initial WS full state is the
    # canonical snapshot-based envelope from build_state_update_envelope.
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    envelope = {"type": "full", "data": {"active": "MAIN", "stateRevision": 3}}
    handler = _control_handler(
        ws=ws,
        radio=SimpleNamespace(connected=True, radio_ready=True),
        server=SimpleNamespace(
            build_state_update_envelope=MagicMock(return_value=envelope)
        ),
    )
    await handler._send_state_snapshot()
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["type"] == "state_update"
    assert msg["data"] == envelope


async def test_send_state_snapshot_minimal_fallback_when_server_missing() -> None:
    # Server-less handler path (handler tests only): no StateStore is available,
    # so a minimal empty full-state envelope is emitted.
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler = _control_handler(
        ws=ws,
        radio=SimpleNamespace(connected=True, radio_ready=False),
        server=None,
    )
    await handler._send_state_snapshot()
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["type"] == "state_update"
    assert msg["data"] == {"type": "full", "data": {}}


async def test_wait_radio_ready_returns_immediately_when_ready() -> None:
    """Gate returns instantly when radio is already ready."""
    handler = _control_handler(
        radio=SimpleNamespace(connected=True, radio_ready=True),
    )
    t0 = asyncio.get_event_loop().time()
    await handler._wait_radio_ready(timeout=2.0)
    elapsed = asyncio.get_event_loop().time() - t0
    assert elapsed < 0.05


async def test_wait_radio_ready_returns_immediately_when_no_radio() -> None:
    """Gate returns instantly when radio is None (offline mode)."""
    handler = _control_handler(radio=None)
    t0 = asyncio.get_event_loop().time()
    await handler._wait_radio_ready(timeout=2.0)
    elapsed = asyncio.get_event_loop().time() - t0
    assert elapsed < 0.05


async def test_wait_radio_ready_waits_then_succeeds() -> None:
    """Gate waits until radio becomes ready mid-poll."""
    radio = SimpleNamespace(connected=True, radio_ready=False)
    handler = _control_handler(radio=radio)

    async def _flip_ready() -> None:
        await asyncio.sleep(0.25)
        radio.radio_ready = True

    task = asyncio.create_task(_flip_ready())
    t0 = asyncio.get_event_loop().time()
    await handler._wait_radio_ready(timeout=2.0)
    elapsed = asyncio.get_event_loop().time() - t0
    assert 0.2 < elapsed < 1.0
    await task


async def test_wait_radio_ready_times_out_gracefully() -> None:
    """Gate gives up after timeout and does not raise."""
    handler = _control_handler(
        radio=SimpleNamespace(connected=True, radio_ready=False),
    )
    t0 = asyncio.get_event_loop().time()
    await handler._wait_radio_ready(timeout=0.3)
    elapsed = asyncio.get_event_loop().time() - t0
    assert 0.25 < elapsed < 0.6


async def test_handle_command_response_paths() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler = _control_handler(
        ws=ws, radio=SimpleNamespace(connected=True), server=None
    )

    await handler._handle_command({"id": "a", "name": "bad", "params": {}})
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is False and msg["error"] == "unknown_command"

    handler = _control_handler(
        ws=ws, radio=None, server=SimpleNamespace(command_queue=_QueueRecorder())
    )
    await handler._handle_command(
        {"id": "b", "name": "set_freq", "params": {"freq": 1}}
    )
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is False and msg["error"] == "no_radio"

    queue = _QueueRecorder()
    handler = _control_handler(
        ws=ws,
        radio=SimpleNamespace(connected=True),
        server=SimpleNamespace(command_queue=queue),
    )
    await handler._handle_command(
        {"id": "c", "name": "set_freq", "params": {"freq": 123}}
    )
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True and msg["result"]["freq"] == 123

    # Reset rate limiter so second command isn't throttled
    handler._cmd_last.clear()
    await handler._handle_command({"id": "d", "name": "set_freq", "params": {}})
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is False and msg["error"] == "command_failed"


@virtual_clock
async def test_websocket_queued_tuning_write_replaced_ends_superseded(
    clock: VirtualClock,
) -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    queue = CommandQueue()
    # Built directly (not via _control_handler) so the session id and the
    # pacing clock are the virtual one: nothing here reads the real clock or
    # sleeps for real.
    handler = ControlHandler(
        ws,
        SimpleNamespace(connected=True),
        "9.9.9",
        "IC-7610",
        server=SimpleNamespace(command_queue=queue),
        session_id="tuning-burst",
        clock=clock,
    )

    await clock.elapse(1)
    for cmd_id, freq in (("first", 14_074_000), ("latest", 14_075_000)):
        await handler._handle_command(
            {
                "id": cmd_id,
                "name": "set_freq",
                "params": {"freq": freq, "receiver": 0},
            }
        )
        # Past the 50 ms pacing window the next frame dispatches immediately,
        # so the still-queued earlier write is replaced inside the queue's
        # tuning segment rather than by the pacing coalescer.
        await clock.elapse(0.06)

    entry = queue.take_entry()
    assert entry is not None
    assert entry.command == SetFreq(14_075_000)
    assert queue.take_entry() is None

    replies = {
        msg["id"]: msg
        for call in ws.send_text.await_args_list
        if (msg := decode_json(call.args[0]))["type"] == "response"
    }
    # Both frames got the enqueue ACK; the replaced write reports its outcome
    # as a lifecycle event, never as a second response frame.
    assert replies["first"]["ok"] is True
    assert replies["first"]["result"] == {"freq": 14_074_000, "receiver": 0}
    assert replies["latest"]["ok"] is True
    assert replies["latest"]["result"] == {"freq": 14_075_000, "receiver": 0}
    events = handler._command_service.lifecycle_events()  # noqa: SLF001
    assert [event.state for event in events if event.command_id == "first"] == [
        "accepted",
        "queued",
        "sent",
        "acknowledged",
        "superseded",
    ]
    assert [event.state for event in events if event.command_id == "latest"] == [
        "accepted",
        "queued",
        "sent",
        "acknowledged",
    ]
    assert all(event.source == "websocket" for event in events)


async def test_websocket_set_freq_enters_command_service_and_preserves_queue() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    queue = _QueueRecorder()
    handler = _control_handler(
        ws=ws,
        radio=SimpleNamespace(connected=True),
        server=SimpleNamespace(command_queue=queue),
    )

    await handler._handle_command(
        {
            "id": "ws-set-freq",
            "name": "set_freq",
            "params": {"freq": 14_074_000, "receiver": 0},
        }
    )

    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True
    assert msg["result"] == {"freq": 14_074_000, "receiver": 0}
    assert isinstance(queue.items[-1], SetFreq)
    events = handler._command_service.lifecycle_events()  # noqa: SLF001
    assert [event.state for event in events[:4]] == [
        "accepted",
        "queued",
        "sent",
        "acknowledged",
    ]
    assert events[0].command_id == "ws-set-freq"
    assert events[0].source == "websocket"


async def test_ws_radio_connect_messages_are_unknown_types() -> None:
    """MOR-3777: connect/disconnect is REST-only; the WS types are ignored."""
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    radio = SimpleNamespace(
        connected=False,
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        soft_reconnect=AsyncMock(),
        soft_disconnect=AsyncMock(),
    )
    h = _control_handler(ws=ws, radio=radio)

    await h._handle_text(encode_json({"type": "radio_connect", "id": "c"}))
    radio.connected = True
    await h._handle_text(encode_json({"type": "radio_disconnect", "id": "d"}))

    for method in (
        radio.connect,
        radio.disconnect,
        radio.soft_reconnect,
        radio.soft_disconnect,
    ):
        method.assert_not_awaited()
    ws.send_text.assert_not_awaited()
    assert not hasattr(h, "_handle_radio_connect")
    assert not hasattr(h, "_handle_radio_disconnect")


async def test_audio_broadcaster_subscribe_unsubscribe_lifecycle() -> None:
    radio = _RelayRadio()
    broadcaster = AudioBroadcaster(radio)
    q1 = await broadcaster.subscribe()
    q2 = await broadcaster.subscribe()
    # AudioBus starts RX on first subscriber
    radio._start_rx.assert_awaited_once()
    await broadcaster.unsubscribe(q1)
    radio._stop_rx.assert_not_awaited()
    await broadcaster.unsubscribe(q2)
    # Give the scheduled stop task a chance to run
    await asyncio.sleep(0.05)
    radio._stop_rx.assert_awaited_once()


async def test_audio_broadcaster_codec_and_frame_metadata() -> None:
    radio = _RelayRadio(codec=AudioCodec.OPUS_2CH, sample_rate=96_000)
    bus = radio.audio_bus
    assert isinstance(radio, AudioCapable)
    assert "start_audio_rx_opus" in type(radio).__dict__
    assert "stop_audio_rx_opus" in type(radio).__dict__
    assert "audio" in runtime_capabilities(radio)
    assert callable(bus.subscribe)
    broadcaster = AudioBroadcaster(radio)
    queue = await broadcaster.subscribe()

    # Deliver a packet through the bus
    bus._on_opus_packet(None)  # should be skipped
    bus._on_opus_packet(AudioPacket(ident=0, send_seq=1, data=b"\xaa\xbb\xcc"))

    await asyncio.sleep(0.1)
    frame = queue.get_nowait()
    assert frame[1] == AUDIO_CODEC_OPUS
    assert struct.unpack_from("<H", frame, 4)[0] == 960
    assert frame[6] == 2
    assert frame[AUDIO_HEADER_SIZE:] == b"\xaa\xbb\xcc"

    await broadcaster.unsubscribe(queue)


async def test_audio_broadcaster_start_relay_failure() -> None:
    failing_radio = _RelayRadio(
        codec=AudioCodec.OPUS_1CH,
        start_error=RuntimeError("start fail"),
    )
    bus = failing_radio.audio_bus

    bad = AudioBroadcaster(failing_radio)
    await bad._start_relay()
    # RX failed to start: not active, and the bus subscription was rolled
    # back (MOR-582) — no registered-but-silent subscriber remains.
    assert not bus.rx_active
    assert bus.subscriber_count == 0


async def test_audio_broadcaster_start_relay_failure_notifies_ws_client() -> None:
    """MOR-582: a failed RX start sends an ``error`` envelope to the WS
    client instead of presenting "subscribed" with dead air forever.

    MOR-3823: the envelope carries only the failure CATEGORY, never the
    exception text — a remote client must not read host-side detail."""
    failing_radio = _RelayRadio(
        start_error=RuntimeError("start fail"),
    )
    bus = failing_radio.audio_bus

    ws = SimpleNamespace(send_text=AsyncMock(), is_alive=lambda: True)
    broadcaster = AudioBroadcaster(failing_radio)
    queue = await broadcaster.subscribe(ws=ws)
    assert isinstance(queue, asyncio.Queue)
    assert not bus.rx_active

    ws.send_text.assert_awaited_once()
    envelope = decode_json(ws.send_text.await_args.args[0])
    assert envelope == {
        "type": "error",
        "message": "audio_start: RX audio failed to start: other",
        "reason": "other",
    }


async def test_audio_broadcaster_start_relay_failure_sends_category_only() -> None:
    """MOR-3823: a real pairing refusal (S3 ``serial_ambiguous``) reaches the
    WS client as the category token alone — no part of the exception text,
    including any chained cause."""
    from rigplane.audio._usb_pairing import PairRefused, pairing_refusal_error

    refusal = PairRefused(
        "serial_ambiguous", "usb_ambiguous", (), ("refused:serial_ambiguous",)
    )
    error = pairing_refusal_error(refusal)
    error.__cause__ = RuntimeError("SECRET-HOST-DETAIL")
    failing_radio = _RelayRadio(start_error=error)

    ws = SimpleNamespace(send_text=AsyncMock(), is_alive=lambda: True)
    broadcaster = AudioBroadcaster(failing_radio)
    await broadcaster.subscribe(ws=ws)

    ws.send_text.assert_awaited_once()
    payload = ws.send_text.await_args.args[0]
    assert decode_json(payload) == {
        "type": "error",
        "message": "audio_start: RX audio failed to start: usb_ambiguous",
        "reason": "usb_ambiguous",
    }
    assert "SECRET-HOST-DETAIL" not in payload
    assert "serial_ambiguous" not in payload
    assert "select explicit RX/TX devices" not in payload


async def test_audio_broadcaster_subscribe_success_sends_no_error_envelope() -> None:
    """MOR-582 success path unchanged: no spurious error on normal subscribe."""
    radio = _RelayRadio()
    bus = radio.audio_bus

    ws = SimpleNamespace(send_text=AsyncMock(), is_alive=lambda: True)
    broadcaster = AudioBroadcaster(radio)
    queue = await broadcaster.subscribe(ws=ws)
    assert bus.rx_active
    ws.send_text.assert_not_awaited()
    await broadcaster.unsubscribe(queue)
    await asyncio.sleep(0.05)  # let the scheduled bus unsubscribe complete


async def test_audio_broadcaster_without_radio_noops() -> None:
    broadcaster = AudioBroadcaster(None)
    queue = await broadcaster.subscribe()
    assert isinstance(queue, asyncio.Queue)
    await broadcaster._stop_relay()


async def test_audio_broadcaster_reap_dead_clients_removes_dead_ws() -> None:
    """reap_dead_clients removes clients with dead WebSocket (#687)."""
    broadcaster = AudioBroadcaster(None)
    alive_ws = SimpleNamespace(is_alive=lambda: True)
    dead_ws = SimpleNamespace(is_alive=lambda: False)
    q1 = await broadcaster.subscribe(ws=alive_ws)
    q2 = await broadcaster.subscribe(ws=dead_ws)
    assert len(broadcaster._clients) == 2
    reaped = await broadcaster.reap_dead_clients()
    assert reaped == 1
    assert id(q1) in broadcaster._clients
    assert id(q2) not in broadcaster._clients


async def test_audio_broadcaster_reap_preserves_ws_less_clients() -> None:
    """reap_dead_clients must NOT remove ws-less clients (used by PCM tap consumers)."""
    broadcaster = AudioBroadcaster(None)
    q1 = await broadcaster.subscribe()  # no ws — legitimate internal consumer
    q2 = await broadcaster.subscribe(ws=SimpleNamespace(is_alive=lambda: True))
    assert len(broadcaster._clients) == 2
    reaped = await broadcaster.reap_dead_clients()
    assert reaped == 0
    assert id(q1) in broadcaster._clients
    assert id(q2) in broadcaster._clients


async def test_audio_broadcaster_reap_stops_relay_when_empty() -> None:
    """reap_dead_clients stops relay when last client is reaped (#687)."""
    broadcaster = AudioBroadcaster(None)
    dead_ws = SimpleNamespace(is_alive=lambda: False)
    await broadcaster.subscribe(ws=dead_ws)
    # Mark subscription as active so _stop_relay path triggers
    broadcaster._subscription = object()  # truthy sentinel
    broadcaster._stop_relay = AsyncMock()  # type: ignore[method-assign]
    reaped = await broadcaster.reap_dead_clients()
    assert reaped == 1
    assert len(broadcaster._clients) == 0
    broadcaster._stop_relay.assert_awaited_once()


class _WebTxRadio:
    capabilities = {"audio", "tx"}
    backend_id = "yaesu_cat"
    has_usb_audio = True
    audio_bus = None

    def __init__(
        self,
        codec: AudioCodec,
        sample_rate: int,
        *,
        contract: AudioStreamContract | None = None,
        start_error: BaseException | None = None,
        push_error: Exception | None = None,
        explicit_codec: bool = False,
    ) -> None:
        self.audio_codec = contract.rx_codec if contract else codec
        self.audio_sample_rate = sample_rate
        self.audio_stream_contract = contract
        if explicit_codec:
            self.audio_tx_codec = codec
        self._start_audio_tx_opus = AsyncMock(side_effect=start_error)
        self._push_audio_tx_opus = AsyncMock(side_effect=push_error)
        self._stop_audio_tx_opus = AsyncMock()
        self._start_audio_tx_pcm = AsyncMock(side_effect=start_error)
        self._push_audio_tx_pcm = AsyncMock(side_effect=push_error)
        self._stop_audio_tx_pcm = AsyncMock()

    async def start_audio_tx_opus(self) -> None:
        await self._start_audio_tx_opus()

    async def push_audio_tx_opus(self, data: bytes) -> None:
        await self._push_audio_tx_opus(data)

    async def stop_audio_tx_opus(self) -> None:
        await self._stop_audio_tx_opus()

    async def start_audio_tx_pcm(self, *, sample_rate: int) -> None:
        await self._start_audio_tx_pcm(sample_rate=sample_rate)

    async def push_audio_tx_pcm(self, data: bytes) -> None:
        await self._push_audio_tx_pcm(data)

    async def stop_audio_tx_pcm(self) -> None:
        await self._stop_audio_tx_pcm()


def _make_legacy_opus_tx_radio(
    *,
    start_error: BaseException | None = None,
    push_error: Exception | None = None,
) -> _WebTxRadio:
    return _WebTxRadio(
        AudioCodec.OPUS_1CH,
        48_000,
        start_error=start_error,
        push_error=push_error,
        explicit_codec=True,
    )


async def test_audio_handler_reader_control_tx_and_sender_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broadcaster = SimpleNamespace(
        subscribe=AsyncMock(return_value=asyncio.Queue()),
        unsubscribe=AsyncMock(),
        negotiated_rx_format=lambda _q: {"codec": "pcm16"},
        record_tx_stream=lambda _facts: None,
    )
    radio = _make_legacy_opus_tx_radio()
    ws = SimpleNamespace(
        recv=AsyncMock(
            side_effect=[
                (WS_OP_TEXT, b"invalid"),
                (
                    WS_OP_TEXT,
                    encode_json({"type": "audio_start", "direction": "rx"}).encode(
                        "utf-8"
                    ),
                ),
                (
                    WS_OP_TEXT,
                    encode_json({"type": "audio_start", "direction": "tx"}).encode(
                        "utf-8"
                    ),
                ),
                (
                    WS_OP_BINARY,
                    bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_OPUS])
                    + b"\x00" * (AUDIO_HEADER_SIZE - 2)
                    + b"\x11\x22",
                ),
                (
                    WS_OP_TEXT,
                    encode_json({"type": "audio_stop", "direction": "tx"}).encode(
                        "utf-8"
                    ),
                ),
                EOFError(),
            ]
        ),
        send_binary=AsyncMock(),
    )
    handler = AudioHandler(ws, radio, broadcaster)
    await handler._reader_loop()
    assert handler._rx_active is True
    assert handler._tx_active is False
    radio._start_audio_tx_opus.assert_awaited_once()
    radio._push_audio_tx_opus.assert_awaited_once_with(b"\x11\x22")
    radio._stop_audio_tx_opus.assert_awaited_once()

    handler._done.clear()
    frame = b"frame"
    await handler._frame_queue.put(frame)

    async def _send_binary(data: bytes) -> None:
        assert data == frame
        handler._done.set()

    ws.send_binary = AsyncMock(side_effect=_send_binary)
    await handler._sender_loop()
    assert ws.send_binary.await_count == 1

    # Exit with EOFError to hit the sender exception path.
    ws.send_binary = AsyncMock(side_effect=EOFError("closed"))
    handler._done.clear()
    await handler._frame_queue.put(b"x")
    await handler._sender_loop()


async def test_audio_handler_control_and_tx_guard_paths() -> None:
    ws = SimpleNamespace(send_binary=AsyncMock(), recv=AsyncMock())
    radio = _make_legacy_opus_tx_radio(push_error=RuntimeError("boom"))
    broadcaster = SimpleNamespace(
        subscribe=AsyncMock(return_value=asyncio.Queue()),
        unsubscribe=AsyncMock(),
        configure_client_listening=MagicMock(),
        negotiated_rx_format=lambda _q: {"codec": "pcm16"},
        record_tx_stream=lambda _facts: None,
    )
    handler = AudioHandler(ws, radio, broadcaster)

    await handler._start_rx()
    assert handler._rx_active is True
    await handler._handle_control({"type": "audio_stop", "direction": "rx"})
    assert handler._rx_active is False
    broadcaster.unsubscribe.assert_awaited_once()

    handler_no_broadcast = AudioHandler(ws, radio, None)
    await handler_no_broadcast._start_rx()
    await handler_no_broadcast._stop_rx()

    await handler._handle_tx_audio(b"\x00")
    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    radio._start_audio_tx_opus.assert_awaited_once()
    await handler._handle_tx_audio(b"\x00" * (AUDIO_HEADER_SIZE - 1))
    await handler._handle_tx_audio(b"\x00" * AUDIO_HEADER_SIZE)
    await handler._handle_tx_audio(
        bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_OPUS])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + b"\x99"
    )
    radio._push_audio_tx_opus.assert_awaited_once_with(b"\x99")
    await handler._handle_control({"type": "audio_stop", "direction": "tx"})
    radio._stop_audio_tx_opus.assert_awaited_once()
    assert handler._tx_active is False


async def test_audio_handler_tx_already_transmitting_is_tolerated() -> None:
    """_handle_control tolerates 'Already transmitting' from start_audio_tx_opus (#684)."""
    radio = _make_legacy_opus_tx_radio(start_error=RuntimeError("Already transmitting"))

    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    # Handler must survive and set _tx_active = True
    assert handler._tx_active is True
    radio._start_audio_tx_opus.assert_awaited_once()


async def test_audio_handler_tx_other_runtime_error_propagates() -> None:
    """Non-'Already transmitting' RuntimeError still propagates."""
    radio = _make_legacy_opus_tx_radio(start_error=RuntimeError("Something else"))

    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    with pytest.raises(RuntimeError, match="Something else"):
        await handler._handle_control({"type": "audio_start", "direction": "tx"})


def _make_web_tx_contract(
    tx_codec: AudioCodec,
    *,
    tx_sample_rate_hz: int = 16000,
) -> AudioStreamContract:
    return AudioStreamContract(
        rx_codec=AudioCodec.PCM_2CH_16BIT,
        tx_codec=tx_codec,
        rx_sample_rate_hz=tx_sample_rate_hz,
        tx_sample_rate_hz=tx_sample_rate_hz,
        rx_channels=2,
        tx_channels=1,
        rx_codec_source=AudioConfigSource.PROFILE_DEFAULT,
        tx_codec_source=AudioConfigSource.PROFILE_DEFAULT,
        rx_sample_rate_source=AudioConfigSource.PROFILE_DEFAULT,
        tx_sample_rate_source=AudioConfigSource.PROFILE_DEFAULT,
    )


def _make_web_tx_radio(contract: AudioStreamContract) -> _WebTxRadio:
    return _WebTxRadio(
        contract.tx_codec,
        contract.tx_sample_rate_hz,
        contract=contract,
    )


def _make_web_tx_audio_frame(browser_codec: int, audio_data: bytes) -> bytes:
    return (
        bytes([MSG_TYPE_AUDIO_TX, browser_codec])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + audio_data
    )


async def test_audio_handler_drops_opus_browser_tx_for_pcm_contract_on_decode_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._tx_active = True

    class _FailingTranscoder:
        def opus_to_pcm(self, _data: bytes) -> bytes:
            raise RuntimeError("decode failed")

    handler._transcoder = _FailingTranscoder()  # type: ignore[assignment]
    handler._transcoder_rate = 16000

    with caplog.at_level("WARNING", logger="rigplane.web.handlers.audio"):
        await handler._handle_tx_audio(
            _make_web_tx_audio_frame(AUDIO_CODEC_OPUS, b"opus-frame")
        )

    radio._push_audio_tx_pcm.assert_not_awaited()
    radio._push_audio_tx_opus.assert_not_awaited()
    assert any(
        "incoming_codec=opus" in record.message
        and "radio_tx_codec=PCM_1CH_16BIT" in record.message
        and "sample_rate=16000" in record.message
        and "action=dropped_transcode_failed" in record.message
        for record in caplog.records
    )


async def test_audio_handler_preserves_native_opus_browser_tx_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH, tx_sample_rate_hz=48000)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)

    def _missing_transcoder(**_kwargs: object) -> object:
        raise RuntimeError("opus backend unavailable")

    monkeypatch.setattr(
        "rigplane.web.handlers.audio.create_pcm_opus_transcoder",
        _missing_transcoder,
    )
    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    await handler._handle_tx_audio(
        _make_web_tx_audio_frame(AUDIO_CODEC_OPUS, b"opus-frame")
    )

    radio._start_audio_tx_opus.assert_awaited_once()
    radio._start_audio_tx_pcm.assert_not_awaited()
    radio._push_audio_tx_opus.assert_awaited_once_with(b"opus-frame")
    radio._push_audio_tx_pcm.assert_not_awaited()


async def test_audio_handler_audio_stop_without_snapshot_is_noop() -> None:
    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH, tx_sample_rate_hz=48000)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)

    await handler._handle_control({"type": "audio_stop", "direction": "tx"})

    assert handler._tx_active is False
    radio._stop_audio_tx_opus.assert_not_awaited()
    radio._stop_audio_tx_pcm.assert_not_awaited()


async def test_audio_handler_decodes_opus_browser_tx_for_pcm_contract() -> None:
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._transcoder = SimpleNamespace(opus_to_pcm=lambda data: b"pcm-frame")
    handler._transcoder_rate = 16000
    handler._tx_active = True

    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    await handler._handle_tx_audio(
        bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_OPUS])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + b"opus-frame"
    )
    await handler._handle_control({"type": "audio_stop", "direction": "tx"})

    radio._start_audio_tx_pcm.assert_awaited_once_with(sample_rate=16000)
    radio._start_audio_tx_opus.assert_not_awaited()
    radio._push_audio_tx_pcm.assert_awaited_once_with(b"pcm-frame")
    radio._push_audio_tx_opus.assert_not_awaited()
    radio._stop_audio_tx_pcm.assert_awaited_once()
    radio._stop_audio_tx_opus.assert_not_awaited()


async def test_audio_handler_pushes_pcm_browser_tx_directly() -> None:
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT, tx_sample_rate_hz=48000)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._transcoder = SimpleNamespace(opus_to_pcm=lambda data: data)
    handler._transcoder_rate = 48000
    handler._tx_active = True

    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    await handler._handle_tx_audio(
        bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_PCM16])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + b"pcm-frame"
    )

    radio._start_audio_tx_pcm.assert_awaited_once_with(sample_rate=48000)
    radio._push_audio_tx_pcm.assert_awaited_once_with(b"pcm-frame")
    radio._push_audio_tx_opus.assert_not_awaited()


def _tx_frame_warning_messages(
    caplog: pytest.LogCaptureFixture, action: str
) -> list[str]:
    return [
        record.message
        for record in caplog.records
        if record.levelname == "WARNING" and action in record.message
    ]


async def test_tx_frame_warnings_throttled_not_logged_once_per_frame(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MOR-1788: a stuck per-frame failure must not log once per frame.

    Policy (same as the UDP error throttle in ``core.transport``): the first
    three occurrences log in full, then every hundredth carries the count of
    suppressed occurrences.  Frames are still dropped — behavior unchanged.
    """
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._tx_active = True  # _transcoder stays None → no-transcoder drop path

    with caplog.at_level("WARNING", logger="rigplane.web.handlers.audio"):
        for _ in range(250):
            await handler._handle_tx_audio(
                _make_web_tx_audio_frame(AUDIO_CODEC_OPUS, b"opus-frame")
            )

    messages = _tx_frame_warning_messages(caplog, "action=dropped_no_transcoder")
    assert len(messages) == 5  # first 3 in full, then #100 and #200
    assert "(#1)" in messages[0]
    assert "(#3)" in messages[2]
    assert "(#100, suppressed 96)" in messages[3]
    assert "(#200, suppressed 99)" in messages[4]
    radio._push_audio_tx_pcm.assert_not_awaited()
    radio._push_audio_tx_opus.assert_not_awaited()


async def test_tx_frame_warning_counters_reset_between_tx_sessions(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MOR-1788: counters are per TX session — a recurrence in a later
    session is never hidden behind a suppressed count from an earlier one."""
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    # Host-independent: the transcoder factory fails regardless of whether
    # libopus exists on the machine, leaving the no-transcoder guard active.
    monkeypatch.setattr(
        audio_module,
        "create_pcm_opus_transcoder",
        MagicMock(side_effect=RuntimeError("factory failed")),
    )

    frame = _make_web_tx_audio_frame(AUDIO_CODEC_OPUS, b"opus-frame")
    with caplog.at_level("WARNING", logger="rigplane.web.handlers.audio"):
        await handler._handle_control({"type": "audio_start", "direction": "tx"})
        for _ in range(4):
            await handler._handle_tx_audio(frame)
        await handler._handle_control({"type": "audio_stop", "direction": "tx"})

        await handler._handle_control({"type": "audio_start", "direction": "tx"})
        await handler._handle_tx_audio(frame)

    messages = _tx_frame_warning_messages(caplog, "action=dropped_no_transcoder")
    # Session 1: #1..#3 in full (4th suppressed); session 2 restarts at #1.
    assert len(messages) == 4
    for index, message in enumerate(messages[:3]):
        assert f"(#{index + 1})" in message
    assert "(#1)" in messages[-1]


class _NeutralWebTxRadio(_WebTxRadio):
    def __init__(self, contract: AudioStreamContract) -> None:
        super().__init__(
            contract.tx_codec, contract.tx_sample_rate_hz, contract=contract
        )
        self.audio_tx_codec = contract.tx_codec
        self.audio_duplex_mode = "full"
        self._start_tx = AsyncMock()
        self._push_tx = AsyncMock()
        self._stop_tx = AsyncMock()

    async def start_tx(self) -> None:
        await self._start_tx()

    async def push_tx(self, data: bytes) -> None:
        await self._push_tx(data)

    async def stop_tx(self) -> None:
        await self._stop_tx()


def _make_neutral_tx_radio(contract: AudioStreamContract) -> _NeutralWebTxRadio:
    """Legacy fake radio extended with the neutral AudioTransport surface."""
    return _NeutralWebTxRadio(contract)


class _WebTxLease:
    """Minimal stand-in for the AudioSession TX lease (MOR-580)."""

    def __init__(self) -> None:
        self.released = False
        self.pushed: list[bytes] = []

    async def push(self, data: bytes) -> None:
        self.pushed.append(data)

    async def release(self) -> None:
        self.released = True


class _WebTxSession:
    def __init__(self, lease: _WebTxLease) -> None:
        self._lease = lease
        self.acquired: list[str] = []

    async def acquire_tx(self, client: str) -> _WebTxLease:
        self.acquired.append(client)
        return self._lease


class _SessionTxRadio(_NeutralWebTxRadio):
    """Neutral fake radio that also owns an AudioSession → ``path="session"``."""

    def __init__(self, contract: AudioStreamContract, lease: _WebTxLease) -> None:
        super().__init__(contract)
        self.audio_session = _WebTxSession(lease)


async def test_browser_tx_audio_endpoint_matches_real_provider_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload: dict[str, object] = {}

    async def capture(_writer, body: bytes, _headers) -> None:
        payload.update(decode_json(body.decode()))

    monkeypatch.setattr(server_module, "_send_json", capture)
    radios = (
        IcomRadio("192.168.55.40", model="IC-7610"),
        YaesuCatRadio("/dev/null", audio_driver=SimpleNamespace()),
    )
    keys = ("audioTx", "audioTxRoute", "audioTxRequiredModInputSource")
    for radio in radios:
        payload.clear()
        facts = browser_tx_audio_facts(radio)
        await WebServer(radio)._serve_capabilities(SimpleNamespace())  # noqa: SLF001
        assert tuple(payload[key] for key in keys) == (
            facts.available,
            facts.route,
            facts.required_mod_input_source,
        )
        assert {key for key in payload if key.startswith("audioTx")} == set(keys)


async def test_browser_tx_audio_uses_one_snapshot_after_radio_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH)
    radio, replacement = (
        _make_neutral_tx_radio(contract),
        _make_neutral_tx_radio(contract),
    )
    counted = MagicMock(wraps=audio_module.browser_tx_audio_facts)
    monkeypatch.setattr(audio_module, "browser_tx_audio_facts", counted)
    handler = AudioHandler(SimpleNamespace(send_text=AsyncMock()), radio)
    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    radio.push_tx, radio.stop_tx = replacement.push_tx, replacement.stop_tx
    handler._radio = replacement
    await handler._handle_tx_audio(
        _make_web_tx_audio_frame(AUDIO_CODEC_OPUS, b"captured")
    )
    await handler._handle_control({"type": "audio_stop", "direction": "tx"})

    assert counted.call_count == 1
    radio._push_tx.assert_awaited_once_with(b"captured")
    radio._stop_tx.assert_awaited_once()
    replacement._push_tx.assert_not_awaited()
    replacement._stop_tx.assert_not_awaited()


async def test_transcoder_failure_arms_tx_and_drops_only_opus_frames(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MOR-1173: a missing Opus decoder must not deny the whole session.

    ``audio_start`` cannot know which codec the browser will send, and the
    radio here speaks PCM16 — so browser PCM16 needs no transcoder and must
    reach the radio through a real lease.  Only a browser *Opus* frame stays
    fail-closed (#1569), dropped per frame rather than by denying the arm.
    """
    lease = _WebTxLease()
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _SessionTxRadio(contract, lease)
    start = (WS_OP_TEXT, b'{"type":"audio_start","direction":"tx"}')
    opus = (WS_OP_BINARY, _make_web_tx_audio_frame(AUDIO_CODEC_OPUS, b"opus-frame"))
    pcm = (WS_OP_BINARY, _make_web_tx_audio_frame(AUDIO_CODEC_PCM16, b"pcm-frame"))
    stats = (WS_OP_TEXT, b'{"type":"audio_stats","rtt":1}')
    ws = SimpleNamespace(
        recv=AsyncMock(side_effect=[start, opus, pcm, stats, EOFError()]),
        send_text=AsyncMock(),
    )
    handler = AudioHandler(ws, radio, SimpleNamespace(record_client_stats=MagicMock()))
    handler._rx_active = True
    monkeypatch.setattr(
        audio_module,
        "create_pcm_opus_transcoder",
        MagicMock(side_effect=RuntimeError("factory failed")),
    )

    with caplog.at_level("WARNING", logger="rigplane.web.handlers.audio"):
        await handler._reader_loop()

    assert ws.recv.await_count == 5
    assert handler._rx_active is True
    # Armed despite the missing decoder, and the TX lease really was taken.
    assert handler._tx_active is True
    assert handler._transcoder is None
    assert radio.audio_session.acquired == ["web"]
    assert handler._tx_lease is lease
    # PCM16 reached the radio; the Opus frame stayed fail-closed.
    assert lease.pushed == [b"pcm-frame"]
    # The session is never denied — but since MOR-1791 the client IS told
    # which codec survives, so it can stop feeding Opus into a missing
    # decoder.  Advisory ack only: no error envelope is sent.
    sent = [json.loads(call.args[0]) for call in ws.send_text.await_args_list]
    assert [m["type"] for m in sent] == ["audio_tx_format"]
    assert sent[0]["codec"] == "pcm16"
    assert sent[0]["opus_decode"] is False
    messages = [record.message for record in caplog.records]
    assert any("action=dropped_no_transcoder" in message for message in messages)
    assert any("TX Opus decoder unavailable" in message for message in messages)


@pytest.mark.parametrize("failure", ["denial", "runtime", "base", "cancel"])
async def test_failed_rearm_dekeys_prior_lease_less_tx_once(failure: str) -> None:
    radio = _make_neutral_tx_radio(_make_web_tx_contract(AudioCodec.OPUS_1CH))
    handler = AudioHandler(SimpleNamespace(send_text=AsyncMock()), radio)
    start = {"type": "audio_start", "direction": "tx"}
    await handler._handle_control(start)

    if failure == "denial":
        radio.capabilities = {"audio"}
        await handler._handle_control(start)
    elif failure == "cancel":
        entered = asyncio.Event()

        async def hang() -> None:
            entered.set()
            await asyncio.Event().wait()

        radio._start_tx.side_effect = hang
        task = asyncio.create_task(handler._handle_control(start))
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        radio._start_tx.side_effect = (
            RuntimeError("start failed") if failure == "runtime" else SystemExit()
        )
        with pytest.raises((RuntimeError, SystemExit)):
            await handler._handle_control(start)

    assert handler._tx_active is False
    await handler._stop_tx(reason="final cleanup")
    radio._stop_tx.assert_awaited_once()


async def test_neutral_tx_stop_without_snapshot_is_safe_and_idempotent() -> None:
    radio = _make_neutral_tx_radio(_make_web_tx_contract(AudioCodec.OPUS_1CH))
    handler = AudioHandler(SimpleNamespace(send_text=AsyncMock()), radio)
    start = {"type": "audio_start", "direction": "tx"}
    stop = {"type": "audio_stop", "direction": "tx"}
    await handler._handle_control(stop)
    radio.capabilities = {"audio"}
    await handler._handle_control(start)
    await handler._handle_control(stop)
    radio._stop_tx.assert_not_awaited()

    radio.capabilities.add("tx")
    await handler._handle_control(start)
    await handler._handle_control(stop)
    await handler._handle_control(stop)
    radio._stop_tx.assert_awaited_once()


async def test_audio_handler_neutral_radio_uses_start_tx_and_stop_tx() -> None:
    """audio_start/audio_stop tx use the neutral surface, no codec branching."""
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_neutral_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._transcoder = SimpleNamespace(opus_to_pcm=lambda data: data)
    handler._transcoder_rate = 16000

    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    assert handler._tx_active is True
    radio._start_tx.assert_awaited_once_with()
    radio._start_audio_tx_pcm.assert_not_awaited()
    radio._start_audio_tx_opus.assert_not_awaited()

    await handler._handle_control({"type": "audio_stop", "direction": "tx"})
    assert handler._tx_active is False
    radio._stop_tx.assert_awaited_once_with()
    radio._stop_audio_tx_pcm.assert_not_awaited()
    radio._stop_audio_tx_opus.assert_not_awaited()


async def test_audio_handler_legacy_radio_keeps_per_codec_branches() -> None:
    """Radios without the neutral surface traverse the legacy codec branches."""
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._transcoder = SimpleNamespace(opus_to_pcm=lambda data: data)
    handler._transcoder_rate = 16000

    await handler._handle_control({"type": "audio_start", "direction": "tx"})
    radio._start_audio_tx_pcm.assert_awaited_once_with(sample_rate=16000)
    radio._start_audio_tx_opus.assert_not_awaited()

    await handler._handle_control({"type": "audio_stop", "direction": "tx"})
    radio._stop_audio_tx_pcm.assert_awaited_once()
    radio._stop_audio_tx_opus.assert_not_awaited()


def test_tx_codec_prefers_first_class_audio_tx_codec() -> None:
    """First-class audio_tx_codec wins over the contract's tx_codec."""
    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH)
    radio = _make_web_tx_radio(contract)
    radio.audio_tx_codec = AudioCodec.PCM_1CH_16BIT
    handler = AudioHandler(SimpleNamespace(), radio, None)
    assert handler._tx_codec() == AudioCodec.PCM_1CH_16BIT


def test_tx_codec_falls_back_to_contract_tx_codec() -> None:
    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH)
    radio = _make_web_tx_radio(contract)  # no audio_tx_codec attribute
    handler = AudioHandler(SimpleNamespace(), radio, None)
    assert handler._tx_codec() == AudioCodec.OPUS_1CH


def test_tx_codec_falls_back_to_audio_codec() -> None:
    radio = SimpleNamespace(
        capabilities={"audio"},
        audio_codec=AudioCodec.OPUS_1CH,
    )
    handler = AudioHandler(SimpleNamespace(), radio, None)
    assert handler._tx_codec() == AudioCodec.OPUS_1CH


async def test_audio_handler_push_tx_byte_compatible_with_legacy_pcm_push() -> None:
    """Browser PCM frame on a PCM radio: push_tx gets the same bytes as
    push_audio_tx_pcm did on the legacy path."""
    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT, tx_sample_rate_hz=48000)
    pcm_bytes = b"pcm-payload-\x01\x02\x03"
    frame = _make_web_tx_audio_frame(AUDIO_CODEC_PCM16, pcm_bytes)
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())

    legacy = _make_web_tx_radio(contract)
    legacy_handler = AudioHandler(ws, legacy, None)
    legacy_handler._tx_active = True
    await legacy_handler._handle_tx_audio(frame)
    legacy._push_audio_tx_pcm.assert_awaited_once_with(pcm_bytes)

    neutral = _make_neutral_tx_radio(contract)
    neutral_handler = AudioHandler(ws, neutral, None)
    neutral_handler._tx_active = True
    await neutral_handler._handle_tx_audio(frame)
    neutral._push_tx.assert_awaited_once_with(pcm_bytes)
    neutral._push_audio_tx_pcm.assert_not_awaited()
    neutral._push_audio_tx_opus.assert_not_awaited()
    # Byte-for-byte identical to what the legacy per-codec path pushed.
    assert neutral._push_tx.await_args.args == legacy._push_audio_tx_pcm.await_args.args


async def test_audio_handler_tolerates_usb_lifecycle_double_start() -> None:
    """Poller-first double start on USB radios raises
    AudioDriverLifecycleError('TX stream already started.') — the handler
    must treat it as the benign already-transmitting case (MOR-541/MOR-544)."""
    from rigplane.audio.usb_driver import AudioDriverLifecycleError

    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_neutral_tx_radio(contract)
    radio._start_tx.side_effect = AudioDriverLifecycleError(
        "TX stream already started."
    )
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._transcoder = SimpleNamespace(opus_to_pcm=lambda data: data)
    handler._transcoder_rate = 16000

    await handler._handle_control({"type": "audio_start", "direction": "tx"})

    assert handler._tx_active is True
    radio._start_tx.assert_awaited_once()


async def test_audio_handler_tolerates_typed_already_started_by_type() -> None:
    """AudioAlreadyStartedError is benign by TYPE, not by message text —
    a message without the legacy magic substrings must still be tolerated
    (MOR-563)."""
    from rigplane.audio.usb_driver import AudioAlreadyStartedError
    from rigplane.web.handlers.audio import _is_benign_tx_restart

    exc = AudioAlreadyStartedError("wording with no magic substrings")
    assert _is_benign_tx_restart(exc) is True

    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_neutral_tx_radio(contract)
    radio._start_tx.side_effect = exc
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._transcoder = SimpleNamespace(opus_to_pcm=lambda data: data)
    handler._transcoder_rate = 16000

    await handler._handle_control({"type": "audio_start", "direction": "tx"})

    assert handler._tx_active is True
    radio._start_tx.assert_awaited_once()


async def test_audio_handler_drops_non_tx_or_unknown_browser_audio_frames() -> None:
    radio = SimpleNamespace(
        capabilities={"audio"},
        push_audio_tx_opus=AsyncMock(),
        push_audio_tx_pcm=AsyncMock(),
    )
    ws = SimpleNamespace(recv=AsyncMock(), send_binary=AsyncMock())
    handler = AudioHandler(ws, radio, None)
    handler._tx_active = True

    await handler._handle_tx_audio(
        bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + b"rx-frame"
    )
    await handler._handle_tx_audio(
        bytes([MSG_TYPE_AUDIO_TX, 0x99])
        + b"\x00" * (AUDIO_HEADER_SIZE - 2)
        + b"unknown-codec-frame"
    )

    radio.push_audio_tx_pcm.assert_not_awaited()
    radio.push_audio_tx_opus.assert_not_awaited()


async def test_audio_handler_run_resets_tx_active_on_exit() -> None:
    """run() finally block must reset _tx_active without an audio-capable radio."""
    ws = SimpleNamespace(
        recv=AsyncMock(side_effect=[EOFError()]),
        send_binary=AsyncMock(),
        close=AsyncMock(),
    )
    handler = AudioHandler(ws, SimpleNamespace(push_audio_tx_opus=AsyncMock()), None)
    handler._tx_active = True
    await handler.run()
    assert handler._done.is_set()
    assert handler._tx_active is False


async def test_audio_handler_run_stops_active_opus_tx_on_reader_exception() -> None:
    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH, tx_sample_rate_hz=48000)
    radio = _make_web_tx_radio(contract)
    ws = SimpleNamespace(
        recv=AsyncMock(side_effect=RuntimeError("reader boom")),
        send_binary=AsyncMock(),
        close=AsyncMock(),
    )
    handler = AudioHandler(ws, radio, None)
    handler._tx_active = True

    await handler.run()

    assert handler._done.is_set()
    assert handler._tx_active is False
    radio._stop_audio_tx_opus.assert_awaited_once()
    radio._stop_audio_tx_pcm.assert_not_awaited()


async def test_audio_handler_run_stops_active_pcm_tx_on_cancellation() -> None:
    class _HangingWs:
        def __init__(self) -> None:
            self.recv_started = asyncio.Event()
            self.send_binary = AsyncMock()
            self.close = AsyncMock()

        async def recv(self) -> tuple[int, bytes]:
            self.recv_started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    contract = _make_web_tx_contract(AudioCodec.PCM_1CH_16BIT)
    radio = _make_web_tx_radio(contract)
    ws = _HangingWs()
    handler = AudioHandler(ws, radio, None)
    handler._tx_active = True
    task = asyncio.create_task(handler.run())

    await asyncio.wait_for(ws.recv_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert handler._done.is_set()
    assert handler._tx_active is False
    radio._stop_audio_tx_pcm.assert_awaited_once()
    radio._stop_audio_tx_opus.assert_not_awaited()


async def test_audio_handler_run_bounds_active_tx_cleanup_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hang() -> None:
        await asyncio.Event().wait()

    contract = _make_web_tx_contract(AudioCodec.OPUS_1CH, tx_sample_rate_hz=48000)
    radio = _make_web_tx_radio(contract)
    radio._stop_audio_tx_opus.side_effect = _hang
    ws = SimpleNamespace(
        recv=AsyncMock(side_effect=[EOFError()]),
        send_binary=AsyncMock(),
        close=AsyncMock(),
    )
    handler = AudioHandler(ws, radio, None)
    handler._tx_active = True
    monkeypatch.setattr(
        "rigplane.web.handlers.audio._TX_CLEANUP_STOP_TIMEOUT_SECONDS",
        0.01,
    )

    await handler.run()

    assert handler._done.is_set()
    assert handler._tx_active is False
    radio._stop_audio_tx_opus.assert_awaited_once()


async def test_audio_handler_run_calls_stop_rx_on_exit() -> None:
    ws = SimpleNamespace(
        recv=AsyncMock(side_effect=[EOFError()]), send_binary=AsyncMock()
    )
    broadcaster = SimpleNamespace(
        subscribe=AsyncMock(return_value=asyncio.Queue()),
        unsubscribe=AsyncMock(),
        configure_client_listening=MagicMock(),
    )
    handler = AudioHandler(
        ws, SimpleNamespace(push_audio_tx_opus=AsyncMock()), broadcaster
    )
    handler._rx_active = True
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    handler._frame_queue = queue
    await handler.run()
    assert handler._done.is_set()
    broadcaster.configure_client_listening.assert_called_once_with(
        queue, requested=False
    )
    broadcaster.unsubscribe.assert_awaited_once_with(queue)


def test_audio_handler_constants_are_expected() -> None:
    assert AUDIO_CODEC_PCM16 != AUDIO_CODEC_OPUS


async def test_enqueue_command_get_dual_watch() -> None:
    """get_dual_watch is a read-only command — bypasses the command queue."""
    radio = _capable_radio()
    radio.get_dual_watch = AsyncMock(return_value=True)
    handler = _control_handler(radio=radio)
    result = await handler._enqueue_command("get_dual_watch", {})
    assert result == {"on": True}
    radio.get_dual_watch.assert_awaited_once()


async def test_enqueue_command_get_dual_watch_no_radio() -> None:
    """get_dual_watch raises when radio is not connected."""
    handler = _control_handler(radio=None)
    with pytest.raises(RuntimeError, match="radio connection not available"):
        await handler._enqueue_command("get_dual_watch", {})


@pytest.mark.asyncio
async def test_get_tuner_status_ws_command() -> None:
    """get_tuner_status is a read-only command — bypasses the command queue."""
    radio = _capable_radio()
    radio.get_tuner_status = AsyncMock(return_value=1)
    handler = _control_handler(radio=radio)
    result = await handler._enqueue_command("get_tuner_status", {})
    assert result == {"status": 1, "label": "ON"}
    radio.get_tuner_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_tuner_status_ws_command_no_radio() -> None:
    """get_tuner_status raises when radio is not connected."""
    handler = _control_handler(radio=None)
    with pytest.raises(RuntimeError, match="radio connection not available"):
        await handler._enqueue_command("get_tuner_status", {})


@pytest.mark.asyncio
async def test_set_tuner_status_ws_command() -> None:
    """set_tuner_status fires the radio method and returns label."""
    radio = _capable_radio()
    radio.set_tuner_status = AsyncMock()
    handler = _control_handler(radio=radio, ptt=False)
    result = await handler._enqueue_command("set_tuner_status", {"value": 2})
    assert result == {"value": 2, "label": "TUNING"}
    radio.set_tuner_status.assert_awaited_once_with(2)


@pytest.mark.asyncio
async def test_set_tuner_status_ws_command_no_radio() -> None:
    """set_tuner_status raises when radio is not connected."""
    handler = _control_handler(radio=None, ptt=False)
    with pytest.raises(RuntimeError, match="no command queue available"):
        await handler._enqueue_command("set_tuner_status", {"value": 1})


@pytest.mark.asyncio
async def test_set_tuner_status_invalid_value() -> None:
    """set_tuner_status raises ValueError for out-of-range values."""
    radio = _capable_radio()
    radio.set_tuner_status = AsyncMock()
    handler = _control_handler(radio=radio)
    with pytest.raises(ValueError, match="tuner value must be 0, 1, or 2"):
        await handler._enqueue_command("set_tuner_status", {"value": 5})


@pytest.mark.asyncio
async def test_set_tuner_status_missing_value() -> None:
    """set_tuner_status raises ValueError when value param is missing."""
    radio = _capable_radio()
    radio.set_tuner_status = AsyncMock()
    handler = _control_handler(radio=radio)
    with pytest.raises(ValueError, match="missing required 'value' parameter"):
        await handler._enqueue_command("set_tuner_status", {})


@pytest.mark.asyncio
async def test_send_cw_text_calls_radio_method() -> None:
    """send_cw_text invokes radio.send_cw_text() and returns the text."""
    radio = _capable_radio()
    radio.send_cw_text = AsyncMock()
    handler = _control_handler(radio=radio)
    result = await handler._enqueue_command("send_cw_text", {"text": "CQ CQ DE KN4KYD"})
    assert result == {"text": "CQ CQ DE KN4KYD"}
    radio.send_cw_text.assert_awaited_once_with("CQ CQ DE KN4KYD")


@pytest.mark.asyncio
async def test_send_cw_text_multi_frame_text_reaches_radio_unchanged() -> None:
    """send_cw_text allows text longer than one CI-V keyer frame."""
    radio = _capable_radio()
    radio.send_cw_text = AsyncMock()
    handler = _control_handler(radio=radio)
    text = "CQ " * 20

    result = await handler._enqueue_command("send_cw_text", {"text": text})

    assert result == {"text": text}
    radio.send_cw_text.assert_awaited_once_with(text)


@pytest.mark.asyncio
async def test_send_cw_text_no_radio_raises() -> None:
    """send_cw_text raises when radio is not connected."""
    handler = _control_handler(radio=None)
    with pytest.raises(RuntimeError, match="radio connection not available"):
        await handler._enqueue_command("send_cw_text", {"text": "CQ"})


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [0xFB, 0xFA])
async def test_stop_cw_text_calls_radio_method(reply: int) -> None:
    """stop_cw_text invokes radio.stop_cw_text() and returns empty dict."""
    radio = IcomRadio("", model="IC-7300")
    radio._check_connected = lambda: None
    radio._send_civ_raw = AsyncMock(
        return_value=parse_civ_frame(
            build_civ_frame(CONTROLLER_ADDR, radio._radio_addr, reply)
        )
    )
    handler = _control_handler(radio=radio)
    result = await handler._enqueue_command("stop_cw_text", {})
    assert result == {}
    radio._send_civ_raw.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_cw_text_no_radio_raises() -> None:
    """stop_cw_text raises when radio is not connected."""
    handler = _control_handler(radio=None)
    with pytest.raises(RuntimeError, match="radio connection not available"):
        await handler._enqueue_command("stop_cw_text", {})


@pytest.mark.asyncio
async def test_get_break_in_delay_returns_level() -> None:
    """get_break_in_delay reads from radio and returns level."""
    radio = _capable_radio()
    radio.get_break_in_delay = AsyncMock(return_value=128)
    handler = _control_handler(radio=radio)
    result = await handler._enqueue_command("get_break_in_delay", {})
    assert result == {"level": 128}
    radio.get_break_in_delay.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_break_in_delay_no_radio_raises() -> None:
    """get_break_in_delay raises when radio is not connected."""
    handler = _control_handler(radio=None)
    with pytest.raises(RuntimeError, match="radio connection not available"):
        await handler._enqueue_command("get_break_in_delay", {})


@pytest.mark.asyncio
async def test_get_dash_ratio_returns_value() -> None:
    """get_dash_ratio reads from radio and returns value."""
    radio = _capable_radio()
    radio.get_dash_ratio = AsyncMock(return_value=30)
    handler = _control_handler(radio=radio)
    result = await handler._enqueue_command("get_dash_ratio", {})
    assert result == {"value": 30}
    radio.get_dash_ratio.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_dash_ratio_no_radio_raises() -> None:
    """get_dash_ratio raises when radio is not connected."""
    handler = _control_handler(radio=None)
    with pytest.raises(RuntimeError, match="radio connection not available"):
        await handler._enqueue_command("get_dash_ratio", {})


@pytest.mark.asyncio
async def test_event_sender_loop_forwards_notifications_without_subscription() -> None:
    """Notifications are sent even when client has not subscribed to 'state'."""
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    handler = _control_handler(ws=ws)
    # Do NOT add "state" to subscribed_streams

    task = asyncio.create_task(handler._event_sender_loop())
    try:
        notification = {
            "type": "notification",
            "level": "success",
            "message": "Radio connected",
            "category": "connection",
        }
        await handler._event_queue.put(notification)
        await asyncio.sleep(0)
        assert ws.send_text.await_count == 1

        # Regular event should still be blocked when not subscribed
        await handler._event_queue.put({"type": "event", "name": "freq_changed"})
        await asyncio.sleep(0)
        assert ws.send_text.await_count == 1  # unchanged
    finally:
        task.cancel()
        await task


# ── MOR-620: PTT truthfulness on a degraded session ──────────────────────


def _degraded_server() -> SimpleNamespace:
    authority = SimpleNamespace(
        submit_ptt=AsyncMock(
            return_value=SimpleNamespace(outcome=ManagedTxOutcome.ACCEPTED)
        )
    )

    def start_ptt_submission(
        on: bool,
        owner: str,
        *,
        ready: asyncio.Future[None],
        expires_at_monotonic: float,
        key: object,
    ) -> asyncio.Task[object]:
        async def complete() -> object:
            await ready
            return await authority.submit_ptt(on, owner)

        del expires_at_monotonic
        return asyncio.create_task(complete())

    authority.start_ptt_submission = start_ptt_submission
    keys = KeyRegistry()
    authority.receive_key = keys.receive_key
    authority.key_is_registered = keys.key_is_registered
    queue = _QueueRecorder()

    async def enqueue_managed_positive_tx(
        *,
        ready: asyncio.Future[None],
        submission: asyncio.Task[object],
        **_kwargs: object,
    ) -> object:
        queue.put_ordered(
            None,
            positive_tx_ready=ready,
            positive_tx_submission=submission,
        )
        ready.set_result(None)
        return await submission

    return SimpleNamespace(
        command_queue=queue,
        command_state_store=StateStore(),
        enqueue_managed_positive_tx=enqueue_managed_positive_tx,
        managed_tx_authority=authority,
    )


@pytest.mark.asyncio
async def test_ptt_on_uses_authority_when_radio_not_ready() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    server = _degraded_server()
    radio = _capable_radio()
    radio.connected = True
    radio.radio_ready = False
    handler = _control_handler(ws=ws, radio=radio, server=server)

    await handler._handle_command(
        {"id": "p1", "name": "ptt", "params": {"state": True}}
    )

    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True
    server.managed_tx_authority.submit_ptt.assert_awaited_once_with(
        True, handler._session_id
    )
    assert server.command_queue.items == [None]


@pytest.mark.asyncio
async def test_ptt_on_alias_uses_authority_when_radio_not_ready() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    server = _degraded_server()
    radio = _capable_radio()
    radio.connected = True
    radio.radio_ready = False
    handler = _control_handler(ws=ws, radio=radio, server=server)

    await handler._handle_command({"id": "p2", "name": "ptt_on", "params": {}})

    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True
    server.managed_tx_authority.submit_ptt.assert_awaited_once_with(
        True, handler._session_id
    )
    assert server.command_queue.items == [None]


@pytest.mark.asyncio
async def test_ptt_on_uses_authority_while_backend_reconnecting() -> None:
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    server = _degraded_server()
    radio = _capable_radio()
    radio.conn_state = SimpleNamespace(value="reconnecting")
    handler = _control_handler(ws=ws, radio=radio, server=server)

    await handler._handle_command(
        {"id": "p3", "name": "ptt", "params": {"state": True}}
    )

    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True
    server.managed_tx_authority.submit_ptt.assert_awaited_once_with(
        True, handler._session_id
    )
    assert server.command_queue.items == [None]


@pytest.mark.asyncio
async def test_ptt_off_allowed_when_radio_not_ready() -> None:
    """Unkeying is the safe direction: PTT OFF must always be attempted, even
    on a degraded session (never strand the radio transmitting)."""
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    server = _degraded_server()
    radio = _capable_radio()
    radio.connected = True
    radio.radio_ready = False
    handler = _control_handler(ws=ws, radio=radio, server=server)

    await handler._handle_command(
        {"id": "p4", "name": "ptt", "params": {"state": False}}
    )
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True

    await handler._handle_command({"id": "p5", "name": "ptt_off", "params": {}})
    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True
    assert [
        call.args for call in server.managed_tx_authority.submit_ptt.await_args_list
    ] == [
        (False, handler._session_id),
        (False, handler._session_id),
    ]
    assert server.command_queue.items == []


@pytest.mark.asyncio
async def test_ptt_on_allowed_when_radio_ready() -> None:
    """A healthy session keys normally."""
    ws = SimpleNamespace(outbound_progress=0, send_text=AsyncMock())
    server = _degraded_server()
    radio = _capable_radio()
    radio.connected = True
    radio.radio_ready = True
    handler = _control_handler(ws=ws, radio=radio, server=server)

    await handler._handle_command(
        {"id": "p6", "name": "ptt", "params": {"state": True}}
    )

    msg = decode_json(ws.send_text.await_args_list[-1].args[0])
    assert msg["ok"] is True
    assert msg["result"] == {"state": True}
    server.managed_tx_authority.submit_ptt.assert_awaited_once_with(
        True, handler._session_id
    )
    assert server.command_queue.items == [None]
