"""Capability gates for vocabulary commands, for capability-derived tool tables.

The web dispatch sites call ``ControlHandler._ensure_capability`` inline, so
there is no importable command-to-capability table in the package. This
mapping is the MCP tier's static mirror of those gates: a command is offered
as a tool only when every capability it requires is present in the radio's
live ``/api/v1/capabilities`` response. Commands absent here carry no
capability gate at their web dispatch site (their refusal, when a radio
lacks support, surfaces as the server-side ``unsupported_command`` error).

``tests/test_mcp_tools.py`` fails when a key is not a published vocabulary
command or a value is not in ``rigplane.core.capabilities.KNOWN_CAPABILITIES``,
so this table cannot drift into inventing commands or capability names.
Maintainers: regenerate against ``web/handlers/control.py`` when adding or
moving a ``_ensure_capability`` call site.
"""

from __future__ import annotations

#: command name -> capabilities the active radio must all report.
COMMAND_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "quick_dualwatch": ("dual_rx",),
    "quick_split": ("dual_rx",),
    "reset_filter_width": ("filter_width_radio_default",),
    "scan_set_df_span": ("scan",),
    "scan_set_resume": ("scan",),
    "scan_start": ("scan",),
    "scan_stop": ("scan",),
    "set_anti_vox_gain": ("vox",),
    "set_apf": ("apf",),
    "set_audio_peak_filter": ("apf",),
    "set_auto_notch": ("notch",),
    "set_break_in": ("break_in",),
    "set_break_in_delay": ("break_in",),
    "set_compressor_level": ("compressor",),
    "set_cw_pitch": ("cw",),
    "set_dash_ratio": ("cw",),
    "set_data_mode": ("data_mode",),
    "set_digisel": ("digisel",),
    "set_digisel_shift": ("digisel_shift",),
    "set_drive_gain": ("drive_gain",),
    "set_dual_watch": ("dual_rx",),
    "set_filter_shape": ("filter_shape",),
    "set_if_shift": ("if_shift",),
    "set_ip_plus": ("ip_plus",),
    "set_key_speed": ("cw",),
    "set_main_sub_tracking": ("main_sub_tracking",),
    "set_manual_notch": ("notch",),
    "set_manual_notch_width": ("notch",),
    "set_monitor": ("monitor",),
    "set_monitor_gain": ("monitor",),
    "set_narrow": ("narrow",),
    "set_nb": ("nb",),
    "set_nb_depth": ("nb",),
    "set_nb_level": ("nb",),
    "set_nb_width": ("nb",),
    "set_notch_filter": ("notch",),
    "set_nr": ("nr",),
    "set_nr_level": ("nr",),
    "set_pbt_inner": ("pbt",),
    "set_pbt_outer": ("pbt",),
    "set_preamp": ("preamp",),
    "set_rit_frequency": ("rit",),
    "set_rit_status": ("rit",),
    "set_rit_tx_status": ("rit",),
    "set_rx_antenna": ("rx_antenna",),
    "set_scope_center_type": ("scope",),
    "set_scope_dual": ("scope",),
    "set_scope_during_tx": ("scope",),
    "set_scope_edge": ("scope",),
    "set_scope_fixed_edge": ("scope",),
    "set_scope_hold": ("scope",),
    "set_scope_mode": ("scope",),
    "set_scope_rbw": ("scope",),
    "set_scope_ref": ("scope",),
    "set_scope_speed": ("scope",),
    "set_scope_vbw": ("scope",),
    "set_split": ("split",),
    "set_ssb_tx_bw": ("ssb_tx_bw",),
    "set_twin_peak": ("twin_peak",),
    "set_vox": ("vox",),
    "set_vox_delay": ("vox",),
    "set_vox_gain": ("vox",),
    "speak": ("speech",),
    "switch_scope_receiver": ("scope",),
}
