"""Audio RF geometry follows canonical Icom and Yaesu observations."""

import pytest

from rigplane.audio.scope_source import AudioFftSource
from rigplane.scope.models import Coverage, FollowView
from rigplane.web.scope_sources import WebScopePcmTap
from rigplane.web.server import WebServer, WebConfig
from test_audio_scope_dispatch import _seed_audio_facts


@pytest.mark.parametrize("receiver", ["0", "main"])
@pytest.mark.parametrize(
    "mode,low,high,sideband",
    [
        ("USB", 0, 2400, "upper"),
        ("LSB", -2400, 0, "lower"),
        ("AM", -1200, 1200, "both"),
        ("FM", -1200, 1200, "both"),
    ],
)
def test_audio_passband_reads_observed_provider_geometry(
    receiver, mode, low, high, sideband
):
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    _seed_audio_facts(server, receiver, mode)
    facts = WebScopePcmTap(server).facts()
    assert facts.tuned_hz == 14_074_000
    assert (facts.low_offset_hz, facts.high_offset_hz, facts.sideband) == (
        low,
        high,
        sideband,
    )


def test_audio_passband_refuses_missing_facts():
    server = WebServer(None)
    with pytest.raises(ValueError, match="observed"):
        WebScopePcmTap(server).facts()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,mode,observed,slot,width,low,high",
    [
        ("IC-705", "WFM", None, None, 200_000, -24_000, 24_000),
        ("FTX-1", "FM", None, None, 16_000, -8_000, 8_000),
        ("FTX-1", "AM", None, None, 9_000, -4_500, 4_500),
        ("FTX-1", "FM-N", None, None, 9_000, -4_500, 4_500),
        ("FTX-1", "DATA-FM-N", None, None, 9_000, -4_500, 4_500),
        ("FTX-1", "DATA-FM", None, None, 16_000, -8_000, 8_000),
        ("FTX-1", "AM-N", None, None, 6_000, -3_000, 3_000),
        ("IC-705", "AM", None, None, 9_000, -4_500, 4_500),
        ("IC-705", "AM", None, 4, 9_000, -4_500, 4_500),
        ("IC-705", "AM", None, 2, 6_000, -3_000, 3_000),
        ("IC-705", "AM", 2400, 2, 2400, -1200, 1200),
        ("X6200", "FM", None, None, 48_000, -24_000, 24_000),
    ],
)
async def test_audio_scope_grants_mode_width_or_pcm_bandwidth(
    model, mode, observed, slot, width, low, high
):
    from test_handlers_coverage import _RelayRadio

    frequency = 98_500_000 if mode == "WFM" else 14_074_000
    server = WebServer(_RelayRadio(), WebConfig(radio_model=model))
    _seed_audio_facts(
        server, mode=mode, frequency=frequency, width=observed, filter_num=slot
    )
    source = server._audio_scope_source
    assert isinstance(source, AudioFftSource)
    grant = await source.set_view(FollowView("vfo", 2400))
    assert grant.coverage == Coverage(frequency + low, frequency + high)
    assert server._audio_scope_tap is not None
    facts = server._audio_scope_tap.facts()
    assert facts.high_offset_hz - facts.low_offset_hz == width
    snapshot = server.command_state_store.snapshot()
    status = server._build_public_state_from_snapshot(snapshot)["fieldStatus"][
        "main.filterWidth"
    ]
    assert status["observed"] is (observed is not None)
    assert ("default" in status.get("quality", ())) is (observed is None)


@pytest.mark.parametrize(
    "model,mode,half",
    [
        ("IC-7610", "CW", 1800),
        ("IC-7610", "CW-R", 1800),
        ("IC-7300", "CW", 1800),
        # MOR-5865: a radio that documents no RTTY tones keeps the legacy crop.
        ("IC-705", "RTTY", 1350),
        ("IC-705", "RTTY-R", 1350),
    ],
)
def test_ambiguous_modes_keep_the_legacy_observed_crop(model, mode, half):
    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode)
    facts = WebScopePcmTap(server).facts()
    assert facts.tuned_hz == 14_074_000
    assert (facts.low_offset_hz, facts.high_offset_hz, facts.sideband) == (
        -half,
        half,
        "both",
    )


@pytest.mark.parametrize(
    "model,mode",
    [
        ("IC-7610", "DV"),
        ("IC-7300", "DV"),
        ("FTX-1", "DV"),
        ("FTX-1", "CW"),
        ("FTX-1", "CW-R"),
        ("FTX-1", "RTTY"),
        ("FTX-1", "RTTY-R"),
        ("FTX-1", "WFM"),
    ],
)
def test_unruled_modes_map_full_spectrum(model, mode):
    """Modes with no profile filter rule keep main's full-spectrum placement."""
    from rigplane.audio.scope_source import AudioPassband

    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode, width=None)
    assert WebScopePcmTap(server, sample_rate=48000).facts() == AudioPassband(
        14_074_000, -24000, 24000, "both"
    )


@pytest.mark.parametrize("receiver", ["0", "main"])
@pytest.mark.parametrize(
    "code,sideband,offset", [("3", "upper", -650), ("7", "lower", 650)]
)
def test_explicit_cw_side_from_producer_profile_maps_observed_pitch(
    receiver, code, sideband, offset
):
    from pathlib import Path
    from rigplane.audio.scope_source import AudioPassband
    from rigplane.profiles.rig_loader import load_rig
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    config = load_rig(Path(__file__).resolve().parents[1] / "rigs/ftx1.toml")
    mode = dict(zip(config.mode_codes, config.modes, strict=True))[code]
    server = WebServer(None)
    _seed_audio_facts(server, receiver=receiver, mode=mode, width=500)
    server.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("operator_controls", "cw_pitch"),
            value=650,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )
    assert WebScopePcmTap(server).facts() == AudioPassband(
        14_074_000, -250, 250, sideband, offset
    )


@pytest.mark.parametrize("receiver", ["0", "main"])
@pytest.mark.parametrize(
    "model,mode,sideband,offset",
    [
        ("IC-705", "CW", "upper", -600),
        ("IC-7300", "CW", "upper", -600),
        ("IC-7610", "CW-R", "lower", 600),
        ("X6200", "CW-R", "lower", 600),
    ],
)
def test_plain_cw_with_observed_pitch_sits_at_the_pitch(
    receiver, model, mode, sideband, offset
):
    """MOR-5865: `CW`/`CW-R` map like `CW-U`/`CW-L` once the pitch is observed.

    A 500 Hz CW filter at a 600 Hz pitch passes audio 350..850 Hz. The legacy
    dial-centred crop ignored the pitch, so the follow window held the audio
    around the dial and never the signal.
    """
    from rigplane.audio.scope_source import AudioPassband
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, receiver=receiver, mode=mode, width=500)
    server.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("operator_controls", "cw_pitch"),
            value=600,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )
    assert WebScopePcmTap(server).facts() == AudioPassband(
        14_074_000, -250, 250, sideband, offset
    )


def test_unreadable_cw_pitch_keeps_the_legacy_crop():
    """A pitch the radio cannot report keeps today's crop: no blank scope."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    server = WebServer(None, WebConfig(radio_model="IC-705"))
    _seed_audio_facts(server, mode="CW", width=500)
    server.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("operator_controls", "cw_pitch"),
            value=0,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )
    facts = WebScopePcmTap(server).facts()
    assert facts.sideband == "both" and facts.carrier_offset_hz == 0


@pytest.mark.parametrize(
    "model,mode,sideband,offset",
    [
        ("IC-7300", "RTTY", "upper", -2040),
        ("IC-7300", "RTTY-R", "lower", 2040),
        ("IC-7610", "RTTY", "upper", -2040),
        ("IC-7610", "RTTY-R", "lower", 2040),
    ],
)
def test_rtty_passband_is_centred_on_the_documented_tones(model, mode, sideband, offset):
    """MOR-5865: a 500 Hz RTTY filter passes the two documented tones.

    The profile's `[rtty]` default (mark 2125 Hz, shift 170 Hz) puts the
    passband centre 2040 Hz of audio from the dial, so the window holds
    audio 1790..2290 Hz — mark and space inside it. The legacy dial-centred
    crop (audio −250..250 Hz) never contained a tone.
    """
    from rigplane.audio.scope_source import AudioPassband

    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode, width=500)
    assert WebScopePcmTap(server).facts() == AudioPassband(
        14_074_000, -250, 250, sideband, offset
    )


def test_profile_rtty_tones_are_declared_data_or_absent():
    """MOR-5865: the tones are profile data; a radio without a row has none."""
    from pathlib import Path

    from rigplane.profiles.rig_loader import load_rig

    rigs = Path(__file__).resolve().parents[1] / "rigs"
    assert load_rig(rigs / "ic7300.toml").rtty_tones == (2125, 170)
    assert load_rig(rigs / "ic7610.toml").rtty_tones == (2125, 170)
    assert load_rig(rigs / "ft991a.toml").rtty_tones is None


@pytest.mark.parametrize("code", ["3", "7"])
def test_explicit_cw_side_still_requires_observed_pitch(code):
    from pathlib import Path
    from rigplane.profiles.rig_loader import load_rig

    config = load_rig(Path(__file__).resolve().parents[1] / "rigs/ftx1.toml")
    mode = dict(zip(config.mode_codes, config.modes, strict=True))[code]
    server = WebServer(None)
    _seed_audio_facts(server, receiver="main", mode=mode)
    with pytest.raises(ValueError, match="observed CW pitch"):
        WebScopePcmTap(server).facts()


@pytest.mark.parametrize(
    "code,low,high,sideband",
    [
        ("8", -2400, 0, "lower"),
        ("C", 0, 2400, "upper"),
        ("D", -1200, 1200, "both"),
        ("B", -1200, 1200, "both"),
        ("A", -1200, 1200, "both"),
        ("F", -1200, 1200, "both"),
    ],
)
def test_explicit_audio_alias_from_producer_profile_uses_existing_geometry(
    code, low, high, sideband
):
    from pathlib import Path
    from rigplane.audio.scope_source import AudioPassband
    from rigplane.profiles.rig_loader import load_rig

    config = load_rig(Path(__file__).resolve().parents[1] / "rigs/ftx1.toml")
    mode = dict(zip(config.mode_codes, config.modes, strict=True))[code]
    server = WebServer(None)
    _seed_audio_facts(server, receiver="main", mode=mode, width=2400)
    assert WebScopePcmTap(server).facts() == AudioPassband(
        14_074_000, low, high, sideband
    )
