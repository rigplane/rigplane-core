"""Audio RF geometry follows canonical Icom and Yaesu observations."""

import pytest

from rigplane.audio.scope_source import AudioFftSource
from rigplane.scope.models import Coverage, FollowView
from rigplane.web.scope_sources import WebScopePcmTap
from rigplane.web.server import WebServer, WebConfig
from test_audio_scope_dispatch import _seed_audio_facts


"""Audio RF geometry follows canonical Icom and Yaesu observations (MOR-5865)."""

import pytest

from rigplane.audio.scope_source import AudioPassband, AudioFftSource
from rigplane.scope.models import Coverage, FollowView
from rigplane.web.scope_sources import WebScopePcmTap
from rigplane.web.server import WebServer, WebConfig
from test_audio_scope_dispatch import _seed_audio_facts

NYQUIST = 24_000


def _facts(server, sample_rate=48000):
    return WebScopePcmTap(server, sample_rate=sample_rate).facts()


@pytest.mark.parametrize("receiver", ["0", "main"])
@pytest.mark.parametrize(
    "mode,low,high,sideband",
    [
        # SSB has no low/high cuts in the state: the whole audio range, no
        # guessed 0..BW crop.
        ("USB", 0, NYQUIST, "upper"),
        ("LSB", -NYQUIST, 0, "lower"),
        # An IF width is never an audio range.
        ("AM", -NYQUIST, NYQUIST, "both"),
        ("FM", -NYQUIST, NYQUIST, "both"),
    ],
)
def test_audio_passband_reads_observed_provider_geometry(
    receiver, mode, low, high, sideband
):
    server = WebServer(None, WebConfig(radio_model="IC-7610"))
    _seed_audio_facts(server, receiver, mode)
    facts = _facts(server)
    assert facts.tuned_hz == 14_074_000
    assert (facts.low_offset_hz, facts.high_offset_hz, facts.sideband) == (
        low,
        high,
        sideband,
    )


def test_audio_passband_refuses_missing_facts():
    server = WebServer(None)
    with pytest.raises(ValueError, match="observed"):
        _facts(server)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,mode,observed,slot",
    [
        ("IC-705", "WFM", None, None),
        ("FTX-1", "FM", None, None),
        ("FTX-1", "AM", None, None),
        ("FTX-1", "FM-N", None, None),
        ("FTX-1", "DATA-FM-N", None, None),
        ("FTX-1", "DATA-FM", None, None),
        ("FTX-1", "AM-N", None, None),
        ("IC-705", "AM", None, None),
        ("IC-705", "AM", None, 4),
        ("IC-705", "AM", None, 2),
        ("IC-705", "AM", 2400, 2),
        ("X6200", "FM", None, None),
    ],
)
async def test_double_sideband_modes_grant_the_whole_pcm_range(
    model, mode, observed, slot
):
    """MOR-5865 R5: an IF filter width is never the displayed audio range."""
    from test_handlers_coverage import _RelayRadio

    frequency = 98_500_000 if mode == "WFM" else 14_074_000
    server = WebServer(_RelayRadio(), WebConfig(radio_model=model))
    _seed_audio_facts(
        server, mode=mode, frequency=frequency, width=observed, filter_num=slot
    )
    source = server._audio_scope_source
    assert isinstance(source, AudioFftSource)
    grant = await source.set_view(FollowView("vfo", 2400))
    assert grant.coverage == Coverage(frequency - NYQUIST, frequency + NYQUIST)
    assert server._audio_scope_tap is not None
    snapshot = server.command_state_store.snapshot()
    status = server._build_public_state_from_snapshot(snapshot)["fieldStatus"][
        "main.filterWidth"
    ]
    assert status["observed"] is (observed is not None)
    assert ("default" in status.get("quality", ())) is (observed is None)


@pytest.mark.parametrize(
    "model,mode",
    [
        ("IC-7610", "CW"),
        ("IC-7610", "CW-R"),
        ("IC-7300", "CW"),
        # A radio that documents no RTTY tones guesses none.
        ("IC-705", "RTTY"),
        ("IC-705", "RTTY-R"),
    ],
)
def test_cw_and_rtty_without_their_tone_facts_keep_the_whole_range(model, mode):
    """No observed pitch (or documented tones): no crop, nothing guessed."""
    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode)
    assert _facts(server) == AudioPassband(
        14_074_000, 0, NYQUIST, "upper", 0
    )


@pytest.mark.parametrize(
    "model,mode,expected",
    [
        ("IC-7610", "DV", AudioPassband(14_074_000, -24000, 24000, "both")),
        ("IC-7300", "DV", AudioPassband(14_074_000, -24000, 24000, "both")),
        ("FTX-1", "DV", AudioPassband(14_074_000, -24000, 24000, "both")),
        ("FTX-1", "CW", AudioPassband(14_074_000, 0, 24000, "upper", 0)),
        ("FTX-1", "CW-R", AudioPassband(14_074_000, 0, 24000, "upper", 0)),
        ("FTX-1", "RTTY", AudioPassband(14_074_000, 0, 24000, "upper", 0)),
        ("FTX-1", "RTTY-R", AudioPassband(14_074_000, 0, 24000, "upper", 0)),
        ("FTX-1", "WFM", AudioPassband(14_074_000, -24000, 24000, "both")),
    ],
)
def test_unruled_modes_map_full_spectrum(model, mode, expected):
    """Modes with no profile filter rule keep main's full-spectrum placement."""
    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode, width=None)
    assert _facts(server) == expected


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
    # The window is the passband plus an eighth of the width per side.
    assert _facts(server) == AudioPassband(
        14_074_000, -312.5, 312.5, sideband, offset
    )


@pytest.mark.parametrize("receiver", ["0", "main"])
@pytest.mark.parametrize("model,mode", [
    ("IC-705", "CW"), ("IC-7300", "CW"), ("IC-7610", "CW"), ("IC-7610", "CW-R"),
    ("X6200", "CW"), ("X6200", "CW-R"),
])
def test_plain_cw_with_observed_pitch_sits_at_the_pitch(receiver, model, mode):
    """MOR-5865: a 500 Hz CW filter at a 600 Hz pitch passes audio 350..850 Hz.

    The window is that passband plus a 62.5 Hz margin per side, so a station
    on the pitch sits in its middle. The side of a plain `CW`/`CW-R` name is
    not observed (an IC-705 may demodulate CW on either side), so nothing is
    mirrored: the audio band around the pitch is the same on both sides.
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
    assert _facts(server) == AudioPassband(14_074_000, -312.5, 312.5, "upper", -600)


def test_unreadable_cw_pitch_keeps_the_whole_range():
    """A pitch the radio cannot report crops nothing: no blank scope."""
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
    assert _facts(server) == AudioPassband(14_074_000, 0, NYQUIST, "upper", 0)


@pytest.mark.parametrize("model", ["IC-7300", "IC-7610"])
@pytest.mark.parametrize("mode", ["RTTY", "RTTY-R"])
@pytest.mark.parametrize(
    "width,low,high", [(500, 1897.5, 2522.5), (250, 2053.75, 2366.25)]
)
def test_rtty_window_holds_both_documented_tones(model, mode, width, low, high):
    """MOR-5865 R4: the profile's `[rtty]` default is mark 2125, space 2295.

    The window holds both tones and the whole filter plus its margin, with a
    250 Hz filter as with a 500 Hz one, and the dial is the mark tone. The
    side is not observed, so no RTTY name is mirrored.
    """
    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode, width=width)
    assert _facts(server) == AudioPassband(
        14_074_000, low - 2125, high - 2125, "upper", -2125
    )


def test_observed_if_shift_moves_the_cw_window_with_the_passband():
    """The window follows an observed native IF shift; nothing is cropped."""
    from rigplane.core.state_pipeline_contracts import (
        FieldPath,
        Observation,
        SourceMetadata,
    )

    server = WebServer(None, WebConfig(radio_model="FTX-1"))
    _seed_audio_facts(server, mode="CW", width=500)
    server.command_state_store.apply_current(
        Observation(
            path=FieldPath.global_("operator_controls", "cw_pitch"),
            value=600,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )
    server.command_state_store.apply_current(
        Observation(
            path=FieldPath.receiver("main", "operator_controls", "if_shift"),
            value=200,
            source=SourceMetadata(source="poll_response", provider="test"),
            timestamp_monotonic=0,
        )
    )
    # Audio 800 +- 312.5 Hz; the station on the dial is still its centre.
    assert _facts(server) == AudioPassband(14_074_000, -312.5, 312.5, "upper", -800)


def test_profile_rtty_tones_are_declared_data_or_absent():
    """MOR-5865: the tones are profile data; a radio without a row has none."""
    from pathlib import Path

    from rigplane.profiles.rig_loader import load_rig

    rigs = Path(__file__).resolve().parents[1] / "rigs"
    assert load_rig(rigs / "ic7300.toml").rtty_tones == (2125, 170, "mark")
    assert load_rig(rigs / "ic7610.toml").rtty_tones == (2125, 170, "mark")
    assert load_rig(rigs / "ft991a.toml").rtty_tones is None
    assert load_rig(rigs / "ic705.toml").rtty_tones is None


@pytest.mark.parametrize("code", ["3", "7"])
def test_explicit_cw_side_still_requires_observed_pitch(code):
    from pathlib import Path
    from rigplane.profiles.rig_loader import load_rig

    config = load_rig(Path(__file__).resolve().parents[1] / "rigs/ftx1.toml")
    mode = dict(zip(config.mode_codes, config.modes, strict=True))[code]
    server = WebServer(None)
    _seed_audio_facts(server, receiver="main", mode=mode)
    with pytest.raises(ValueError, match="observed CW pitch"):
        _facts(server)


@pytest.mark.parametrize(
    "code,low,high,sideband",
    [
        ("8", -24000, 0, "lower"),
        ("C", 0, 24000, "upper"),
        ("D", -24000, 24000, "both"),
        ("B", -24000, 24000, "both"),
        ("A", -24000, 24000, "both"),
        ("F", -24000, 24000, "both"),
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
    assert _facts(server) == AudioPassband(14_074_000, low, high, sideband)
