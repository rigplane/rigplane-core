"""Machine-readable command metadata for clients (MOR-5020).

One entry per ``ControlHandler._COMMANDS`` name: the parameters a client
sends, the ``/api/v1/state`` path the command changes, and its effect class.
``.github/scripts/gen-command-vocabulary.py`` publishes this table as the
``metadata`` map of ``contracts/command-vocabulary.json``; nothing else
copies it.

Parameters
    ``params`` lists the parameters in the order a client should build
    them. ``kind`` uses the parameter kind names of the web frontend's
    intent specs (``frontend/src/lib/runtime/commands/radio-intents.ts``).
    ``required`` means a client must send the parameter; the server
    defaults some of them for older clients, which the table does not
    advertise. Accepted legacy aliases (``filter_num``, ``freq_hz``,
    ``level`` for ``set_att``) are not listed. A parameter that keys the
    transmitter for some values carries either ``forbidden_values`` (these
    values key it) or ``safe_values`` (only these values do not).

State field
    A dotted path in the ``/api/v1/state`` payload. A path that starts with
    ``{receiver}`` resolves to ``main`` for ``receiver`` 0 (or an omitted
    receiver) and ``sub`` for 1. ``None`` when the command changes no
    single published path, or when the path depends on another parameter.

Effect class
    ``read`` reads without changing the radio; ``switch`` changes an
    operating control; ``power`` switches the radio on or off or changes
    the transmitted power (RF power, drive gain). Power-off can cut the
    control link (a USB-connected radio cannot be woken by command), so a
    client treats every ``power`` command as confirm-before-run;
    ``radio_write`` stores configuration or memory contents in the radio;
    ``forbidden`` is for commands a client must not send on its own:
    commands that start a transmission, commands that can cut the control
    link, calibration, raw frames, and every command the table does not
    classify (see :func:`command_metadata`).

``tests/test_command_vocabulary_contract.py`` pins the forbidden class to
Core's own transmit classification (``ControlHandler._TX_COMMANDS`` and
``control.starts_transmission``), the state paths to the public state
schema and to the command service's own write targets, and the parameter
kinds to the frontend intent specs (with the vitest file named there).
"""

from __future__ import annotations

import dataclasses
import types
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, Union, get_args, get_origin

from ...core.types import BandStackRegister, MemoryChannel

__all__ = [
    "COMMAND_METADATA",
    "PARAM_KINDS",
    "CommandMetadata",
    "CommandParam",
    "EffectClass",
    "ParamKind",
    "UNCLASSIFIED",
    "command_metadata",
]

ParamKind = Literal[
    "boolean",
    "integer",
    "normalized",
    "normalized-unit",
    "number",
    "receiver",
    "string",
    "vfo",
    "vfo-slot",
    "tuning-source",
]
PARAM_KINDS: tuple[ParamKind, ...] = get_args(ParamKind)

ParamValue = bool | int | float | str


class EffectClass(StrEnum):
    """What a command does to the radio, from a client's point of view."""

    READ = "read"
    SWITCH = "switch"
    POWER = "power"
    RADIO_WRITE = "radio_write"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True, slots=True)
class CommandParam:
    """One parameter a client sends with a command."""

    name: str
    kind: ParamKind
    required: bool = True
    forbidden_values: tuple[ParamValue, ...] = ()
    safe_values: tuple[ParamValue, ...] = ()

    def __post_init__(self) -> None:
        if self.forbidden_values and self.safe_values:
            raise ValueError(
                f"param {self.name!r}: forbidden_values and safe_values exclude "
                "each other"
            )


@dataclass(frozen=True, slots=True)
class CommandMetadata:
    """Client-facing description of one command.

    ``params`` is ``None`` only for an unclassified command, whose
    parameters are unknown.
    """

    effect_class: EffectClass
    params: tuple[CommandParam, ...] | None = ()
    state_field: str | None = None


UNCLASSIFIED = CommandMetadata(effect_class=EffectClass.FORBIDDEN, params=None)

_READ = EffectClass.READ
_SWITCH = EffectClass.SWITCH
_POWER = EffectClass.POWER
_WRITE = EffectClass.RADIO_WRITE
_FORBIDDEN = EffectClass.FORBIDDEN


def _p(name: str, kind: ParamKind, *, required: bool = True) -> CommandParam:
    return CommandParam(name, kind, required)


def _rx(*, required: bool = True) -> CommandParam:
    return CommandParam("receiver", "receiver", required)


def _cmd(
    effect: EffectClass, *params: CommandParam, state: str | None = None
) -> CommandMetadata:
    return CommandMetadata(effect_class=effect, params=params, state_field=state)


def _on(effect: EffectClass = _SWITCH, *, state: str | None = None) -> CommandMetadata:
    return _cmd(effect, _p("on", "boolean"), state=state)


def _on_rx(state: str, *, receiver_required: bool = True) -> CommandMetadata:
    return _cmd(
        _SWITCH,
        _p("on", "boolean"),
        _rx(required=receiver_required),
        state=f"{{receiver}}.{state}",
    )


def _int(
    name: str, effect: EffectClass = _SWITCH, *, state: str | None = None
) -> CommandMetadata:
    return _cmd(effect, _p(name, "integer"), state=state)


def _int_rx(
    name: str, state: str, *, receiver_required: bool = True
) -> CommandMetadata:
    return _cmd(
        _SWITCH,
        _p(name, "integer"),
        _rx(required=receiver_required),
        state=f"{{receiver}}.{state}",
    )


def _kind_for_annotation(annotation: object) -> tuple[ParamKind, bool]:
    """Map a dataclass field type to a param kind and whether it admits None."""
    if get_origin(annotation) in (Union, types.UnionType):
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(members) != 1:
            raise TypeError(f"unsupported field type {annotation!r}")
        kind, _ = _kind_for_annotation(members[0])
        return kind, True
    if annotation is bool:
        return "boolean", False
    if annotation is int:
        return "integer", False
    if annotation is str:
        return "string", False
    raise TypeError(f"unsupported field type {annotation!r}")


def _dataclass_params(cls: type[Any]) -> tuple[CommandParam, ...]:
    """The params of a command whose params are one dataclass's fields."""
    params: list[CommandParam] = []
    for field in dataclasses.fields(cls):
        kind, _nullable = _kind_for_annotation(field.type)
        required = (
            field.default is dataclasses.MISSING
            and field.default_factory is dataclasses.MISSING
        )
        params.append(CommandParam(field.name, kind, required))
    return tuple(params)


# ``set_power`` is the backward-compatible alias of ``set_rf_power``: both
# names reach the same ``SetPower`` write (``control.py: _enqueue_rc_power``).
_RF_POWER = _cmd(
    _POWER,
    _p("level", "number"),
    _p("level_unit", "normalized-unit", required=False),
    state="powerLevel",
)
_SQUELCH = _int_rx("level", "squelch")
_ATTENUATOR = _int_rx("db", "att")
_COMPRESSOR = _on(state="compressorOn")
_IP_PLUS = _on_rx("ipplus")
_VFO = _cmd(_SWITCH, _p("vfo", "vfo"))

_TABLE: dict[str, CommandMetadata] = {
    # Frequency, mode, VFO, RIT, split, data mode.
    "set_freq": _cmd(
        _SWITCH,
        _p("freq", "integer"),
        _rx(required=False),
        state="{receiver}.freqHz",
    ),
    # The written slot is active or unselected depending on ``slot``.
    "set_vfo_freq": _cmd(
        _SWITCH,
        _p("freq", "integer"),
        _rx(),
        _p("slot", "vfo-slot"),
        _p("expected_active_slot", "vfo-slot"),
        _p("provider_generation", "integer"),
    ),
    "set_band": _cmd(_SWITCH, _p("band", "integer"), _rx(required=False)),
    "set_mode": _cmd(
        _SWITCH,
        _p("mode", "string"),
        _p("filter", "integer", required=False),
        _rx(required=False),
        state="{receiver}.mode",
    ),
    "set_filter": _cmd(
        _SWITCH,
        _p("filter", "integer"),
        _rx(required=False),
        state="{receiver}.filter",
    ),
    "set_filter_width": _cmd(
        _SWITCH,
        _p("width", "integer"),
        _rx(required=False),
        state="{receiver}.filterWidth",
    ),
    "reset_filter_width": _cmd(
        _SWITCH, _rx(required=False), state="{receiver}.filterWidth"
    ),
    "set_filter_shape": _int_rx("shape", "filterShape"),
    "set_if_shift": _int_rx("offset", "ifShift"),
    "set_rit_status": _on(state="ritOn"),
    "set_rit_tx_status": _on(state="ritTx"),
    "set_rit_frequency": _int("freq", state="ritFreq"),
    "set_split": _on(state="split"),
    "set_split_freq": _cmd(
        _SWITCH, _p("freq_hz", "integer"), state="main.unselectedVfo.freqHz"
    ),
    "set_split_mode": _cmd(
        _SWITCH,
        _p("mode", "integer"),
        _p("filter_width", "integer", required=False),
        _p("data", "boolean", required=False),
        state="main.unselectedVfo.mode",
    ),
    # ``A``/``B`` move the active slot, ``MAIN``/``SUB`` the active receiver.
    "set_vfo": _VFO,
    "select_vfo": _VFO,
    "vfo_swap": _cmd(_SWITCH),
    "vfo_equalize": _cmd(_SWITCH),
    "set_data_mode": _int_rx("mode", "dataMode"),
    # Digital voice (FreeDV): the published state object carries the same
    # name; ``receiver`` is optional for older clients and defaults to MAIN.
    "set_digital_voice": _cmd(
        _SWITCH,
        _p("enabled", "boolean"),
        _rx(required=False),
        state="digitalVoice",
    ),
    # Transmit keying.
    "ptt": _cmd(_FORBIDDEN, _p("state", "boolean"), state="ptt"),
    "ptt_on": _cmd(_FORBIDDEN, state="ptt"),
    "ptt_off": _cmd(_FORBIDDEN, state="ptt"),
    # Power.
    "set_rf_power": _RF_POWER,
    "set_power": _RF_POWER,
    "set_powerstat": _on(_POWER, state="powerOn"),
    "set_drive_gain": _int("level", _POWER, state="driveGain"),
    # Receiver DSP.
    "set_nb": _on_rx("nb"),
    "set_nr": _on_rx("nr"),
    "set_nr_level": _int_rx("level", "nrLevel"),
    "set_nb_level": _int_rx("level", "nbLevel"),
    "set_nb_depth": _cmd(
        _SWITCH, _p("level", "integer"), _rx(required=False), state="nbDepth"
    ),
    "set_nb_width": _cmd(
        _SWITCH, _p("level", "integer"), _rx(required=False), state="nbWidth"
    ),
    "set_auto_notch": _on_rx("autoNotch"),
    "set_manual_notch": _on_rx("manualNotch"),
    "set_narrow": _on_rx("narrow"),
    "set_notch_filter": _int_rx("value", "notchFilter"),
    "set_manual_notch_width": _int_rx("value", "manualNotchWidth"),
    "set_digisel": _on_rx("digisel"),
    "set_digisel_shift": _int_rx("level", "digiselShift", receiver_required=False),
    "set_ip_plus": _IP_PLUS,
    "set_ipplus": _IP_PLUS,
    "set_pbt_inner": _int_rx("value", "pbtInner"),
    "set_pbt_outer": _int_rx("value", "pbtOuter"),
    "set_agc": _int_rx("mode", "agc"),
    "set_agc_time_constant": _int_rx("value", "agcTimeConstant"),
    "set_apf": _int_rx("mode", "apfTypeLevel"),
    "set_audio_peak_filter": _on_rx("audioPeakFilter", receiver_required=False),
    "set_twin_peak": _on_rx("twinPeakFilter"),
    # Receive and transmit audio.
    "set_af_level": _cmd(
        _SWITCH,
        _p("level", "normalized"),
        _rx(),
        _p("level_unit", "normalized-unit", required=False),
        state="{receiver}.afLevel",
    ),
    "set_rf_gain": _int_rx("level", "rfGain"),
    "set_sql": _SQUELCH,
    "set_squelch": _SQUELCH,
    "set_af_mute": _on_rx("afMute", receiver_required=False),
    "set_monitor_mute": _on(state="monitorMute.on"),
    "audio_retry": _cmd(_SWITCH),
    "set_mic_gain": _int("level", state="micGain"),
    "set_compressor_level": _int("level", state="compressorLevel"),
    "set_comp": _COMPRESSOR,
    "set_compressor": _COMPRESSOR,
    "set_monitor": _on(state="monitorOn"),
    "set_monitor_gain": _int("level", state="monitorGain"),
    "set_ssb_tx_bw": _int("value", state="ssbTxBandwidth"),
    "set_acc1_mod_level": _int("level", _WRITE),
    "set_usb_mod_level": _int("level", _WRITE),
    "set_lan_mod_level": _int("level", _WRITE),
    "set_data_off_mod_input": _int("source", _WRITE, state="dataOffModInput"),
    "set_data1_mod_input": _int("source", _WRITE, state="data1ModInput"),
    "set_data2_mod_input": _int("source", _WRITE, state="data2ModInput"),
    "set_data3_mod_input": _int("source", _WRITE, state="data3ModInput"),
    # Spectrum scope.
    "switch_scope_receiver": _cmd(_SWITCH, _rx(), state="scopeControls.receiver"),
    "set_scope_during_tx": _on(state="scopeControls.duringTx"),
    "set_scope_center_type": _int("center_type", state="scopeControls.centerType"),
    "set_scope_edge": _int("edge", state="scopeControls.edge"),
    "set_scope_fixed_edge": _cmd(
        _SWITCH,
        _p("edge", "integer"),
        _p("start_hz", "integer"),
        _p("end_hz", "integer"),
        state="scopeControls.fixedEdge",
    ),
    "set_scope_vbw": _cmd(
        _SWITCH, _p("narrow", "boolean"), state="scopeControls.vbwNarrow"
    ),
    "set_scope_rbw": _int("rbw", state="scopeControls.rbw"),
    "set_scope_dual": _cmd(_SWITCH, _p("dual", "boolean"), state="scopeControls.dual"),
    "set_scope_mode": _int("mode", state="scopeControls.mode"),
    # Always refused: ``_enqueue_rc_scope`` raises ``CommandUnsupportedError``
    # before anything is queued, because the span is a per-client scope view
    # set through a scope follow subscription. It never keys and never cuts
    # the link; it is forbidden only because no request can succeed.
    "set_scope_span": _int("span", _FORBIDDEN, state="scopeControls.span"),
    "set_scope_speed": _int("speed", state="scopeControls.speed"),
    "set_scope_ref": _int("ref", state="scopeControls.refDb"),
    "set_scope_hold": _on(state="scopeControls.hold"),
    # Front end and antennas.
    "set_att": _ATTENUATOR,
    "set_attenuator": _ATTENUATOR,
    "set_preamp": _int_rx("level", "preamp"),
    "set_antenna_1": _on(state="rxAntenna1"),
    "set_antenna_2": _on(state="rxAntenna2"),
    "set_rx_antenna_ant1": _on(state="rxAntenna1"),
    "set_rx_antenna_ant2": _on(state="rxAntenna2"),
    # The written path is ``rxAntenna<antenna>``.
    "set_rx_antenna": _cmd(_SWITCH, _p("antenna", "integer"), _p("on", "boolean")),
    # Moves the radio's control-port output; can cut the control link.
    "set_civ_output_ant": _on(_FORBIDDEN),
    # System, CW keyer, VOX, scan, repeater.
    "set_system_date": _cmd(
        _WRITE, _p("year", "integer"), _p("month", "integer"), _p("day", "integer")
    ),
    "set_system_time": _cmd(_WRITE, _p("hour", "integer"), _p("minute", "integer")),
    "set_utc_offset": _cmd(
        _WRITE,
        _p("hours", "integer"),
        _p("minutes", "integer"),
        _p("is_negative", "boolean"),
    ),
    "set_cw_pitch": _int("value", state="cwPitch"),
    "set_key_speed": _int("speed", state="keySpeed"),
    # Any break-in mode other than OFF arms CW keying.
    "set_break_in": _cmd(
        _SWITCH,
        CommandParam("mode", "integer", safe_values=(0,)),
        state="breakIn",
    ),
    "set_break_in_delay": _int("level", state="breakInDelay"),
    "set_dash_ratio": _int("value", state="dashRatio"),
    "set_vox": _cmd(
        _SWITCH,
        # Core keys on anything but a literal false, and the handler
        # coerces with bool(): ``1`` or ``"false"`` turns VOX on.
        CommandParam("on", "boolean", safe_values=(False,)),
        state="voxOn",
    ),
    "set_vox_gain": _int("level", state="voxGain"),
    "set_anti_vox_gain": _int("level", state="antiVoxGain"),
    "set_vox_delay": _int("level", state="voxDelay"),
    "speak": _cmd(_SWITCH, _p("mode", "integer", required=False)),
    "set_dial_lock": _on(state="dialLock"),
    "set_dual_watch": _on(state="dualWatch"),
    "set_main_sub_tracking": _on(state="mainSubTracking"),
    "scan_start": _int("type", state="scanning"),
    "scan_stop": _cmd(_SWITCH, state="scanning"),
    "scan_set_df_span": _int("span"),
    "scan_set_resume": _int("mode", state="scanResumeMode"),
    "set_repeater_tone": _on_rx("repeaterTone"),
    "set_repeater_tsql": _on_rx("repeaterTsql"),
    "set_tone_freq": _int_rx("freq", "toneFreq"),
    "set_tsql_freq": _int_rx("freq", "tsqlFreq"),
    "set_repeater_shift": _int_rx("direction", "repeaterShift"),
    "set_repeater_offset": _int_rx("offset_hz", "repeaterOffsetHz"),
    # Reference-oscillator calibration.
    "set_ref_adjust": _int("value", _FORBIDDEN, state="refAdjust"),
    # Turns off the radio's unsolicited reports the link relies on.
    "set_civ_transceive": _on(_FORBIDDEN),
    "set_tuning_step": _int("step", state="tuningStep"),
    # Value 2 starts a tuner cycle, which transmits a carrier.
    "set_tuner_status": _cmd(
        _SWITCH,
        CommandParam("value", "integer", forbidden_values=(2,)),
        state="tunerStatus",
    ),
    # Memory.
    # ``set_memory_mode`` takes either ``source`` alone — the radio's V/M
    # switch — or ``channel`` with ``group``/``recall``; ``source`` combined
    # with any of the others is refused (``control.py:
    # _enqueue_rc_memory``), which a flat parameter list cannot say.
    "set_memory_mode": _cmd(
        _SWITCH,
        _p("channel", "integer", required=False),
        _p("group", "integer", required=False),
        _p("recall", "boolean", required=False),
        _p("source", "tuning-source", required=False),
    ),
    "memory_write": _cmd(
        _WRITE,
        _p("channel", "integer", required=False),
        _p("group", "integer", required=False),
    ),
    "memory_to_vfo": _int("channel"),
    "memory_clear": _cmd(
        _WRITE, _p("channel", "integer"), _p("group", "integer", required=False)
    ),
    "set_memory_contents": CommandMetadata(_WRITE, _dataclass_params(MemoryChannel)),
    "set_bsr": CommandMetadata(_WRITE, _dataclass_params(BandStackRegister)),
    # Band and split extras.
    "set_xfc_status": _on(),
    "get_quick_split": _cmd(_READ),
    "set_quick_split": _on(_WRITE),
    "get_quick_dual_watch": _cmd(_READ),
    "set_quick_dual_watch": _on(_WRITE),
    "quick_dualwatch": _cmd(_SWITCH),
    "quick_split": _cmd(_SWITCH),
    # Raw frames and CW text.
    "send_civ": _cmd(
        _FORBIDDEN,
        _p("command", "integer"),
        _p("sub", "integer", required=False),
        _p("data", "string", required=False),
        _p("wait_response", "boolean", required=False),
    ),
    "send_cw_text": _cmd(_FORBIDDEN, _p("text", "string")),
    "stop_cw_text": _cmd(_SWITCH),
    # Reads RX audio through an FFT tap (``runtime/cw_auto_tuner.py`` has no
    # radio access) and at most queues one ``SetFreq`` on the active
    # receiver (``control.py: ControlHandler._cw_auto_tune``): it never keys.
    "cw_auto_tune": _cmd(_SWITCH),
    # Reads.
    "get_af_mute": _cmd(_READ, _rx(required=False)),
    **{
        name: _cmd(_READ)
        for name in (
            "get_acc1_mod_level",
            "get_band_edge_freq",
            "get_break_in_delay",
            "get_civ_output_ant",
            "get_civ_transceive",
            "get_dash_ratio",
            "get_data1_mod_input",
            "get_data2_mod_input",
            "get_data3_mod_input",
            "get_data_off_mod_input",
            "get_dual_watch",
            "get_lan_mod_level",
            "get_ref_adjust",
            "get_system_date",
            "get_system_time",
            "get_tuner_status",
            "get_tuning_step",
            "get_usb_mod_level",
            "get_utc_offset",
            "get_xfc_status",
        )
    },
}

COMMAND_METADATA: Mapping[str, CommandMetadata] = MappingProxyType(_TABLE)


def command_metadata(name: str) -> CommandMetadata:
    """The client metadata for *name*; unclassified commands are forbidden."""
    return COMMAND_METADATA.get(name, UNCLASSIFIED)
