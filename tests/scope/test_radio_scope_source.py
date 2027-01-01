from pathlib import Path

import pytest

from rigplane.testing.timing import await_until
from rigplane.profiles.rig_loader import load_rig
from rigplane.runtime.radio_scope_source import RadioScopeSource, RadioScopeWriter
from rigplane.scope import ScopeFrame
from rigplane.scope.models import Coverage, FollowView, ScopeSourcePlugin, View
from test_receive_only_profile import _load_receive_only_profile


class Writer(RadioScopeWriter):
    # MOR-4392 round 2: no observed mode on this fake — the source
    # drives the radio as before.
    async def observed_scope_mode(self, receiver):
        return None

    def __init__(self):
        self.writes = []
        self.frequency = 14_100_000

    def on_frame(self, frame):
        pass

    def tuned_frequency(self, receiver):
        return self.frequency

    async def set_output(self, enabled, *, release=True):
        self.writes.append(enabled)

    async def set_center(self, center_hz, span_hz, receiver):
        self.writes.append((center_hz, span_hz, receiver))


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_off_vfo_view_keeps_acquisition_at_tuned_frequency(model):
    source_profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    writer = Writer()
    source = RadioScopeSource(source_profile, writer)
    requested = View(14_200_000, 14_210_000)
    granted = await source.set_view(requested)
    assert granted.view == requested
    # The requested edge is 110 kHz off center: the smallest preset whose
    # ±coverage contains it is 250 kHz (Icom presets are ±half-widths).
    assert granted.coverage == Coverage(13_850_000, 14_350_000)
    assert writer.writes[-1] == (writer.frequency, 250000, 0)
    assert writer.frequency == 14_100_000


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
@pytest.mark.parametrize("vfo_hz", [14_000_000, 14_100_000, 14_175_000, 14_350_000])
async def test_pinned_window_span_covers_it_from_any_vfo_position(model, vfo_hz):
    """A pinned (absolute) view is granted once and never re-sent on a retune
    (MOR-4387 follow-up): the span must cover the WHOLE window wherever the
    VFO sits inside it, so tuning toward an edge cannot leave a blank part.
    A window wider than the widest preset keeps today's partial coverage."""
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    writer = Writer()
    writer.frequency = vfo_hz
    source = RadioScopeSource(profile, writer)
    window = View(14_000_000, 14_350_000)
    granted = await source.set_view(window)
    assert granted.coverage.start_hz <= window.start_hz
    assert granted.coverage.end_hz >= window.end_hz
    assert writer.writes[-1] == (vfo_hz, 500_000, 0)
    # The same single grant is what the VFO sees after it moves anywhere
    # inside the window: no further write is needed.
    for moved in (14_000_000, 14_350_000):
        writer.frequency = moved
        assert source.coverage_for(window).start_hz <= window.start_hz
        assert source.coverage_for(window).end_hz >= window.end_hz


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_pinned_low_frequency_window_grants_coverage_clamped_at_zero(model):
    """MOR-4566: a pinned window at the very bottom of the spectrum — every
    edge a real frequency — selects a preset whose ±coverage reaches below
    0 Hz. The grant is clamped at the spectrum floor instead of raising, and
    the window stays covered. The radio itself stays VFO-centred: the
    production writer (ScopeSession.set_center) never reads center_hz — it
    writes mode=0 and the span index only — so the radio sweeps VFO ± preset
    (−35…165 kHz here) while the grant reports 0…165 kHz. The midpoint the
    assertion below pins is the value set_view passes, which the production
    writer ignores."""
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    writer = Writer()
    writer.frequency = 65_000
    source = RadioScopeSource(profile, writer)
    window = View(30_000, 100_000)
    granted = await source.set_view(window)
    assert granted.view == window
    assert granted.coverage == Coverage(0, 165_000)
    assert writer.writes[-1] == ((0 + 165_000) / 2, 100_000, 0)


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_center_frame_reaching_below_zero_is_clamped_and_out_of_range(model):
    """MOR-4566 (review F1): the grant clamp admits the configuration
    whose frames then raised the very ValueError it fixed. At VFO 65 kHz
    with the ±100 kHz preset every CENTER frame sweeps −35…165 kHz (the
    assembler synthesises center ± bandwidth for mode 0), and
    Coverage(-35000, …) raised per frame. A sweep reaching below 0 Hz is
    published clamped at the spectrum floor and marked out of range; the
    bins below 0 Hz do not exist, so no pixels are published. The wire
    form is fed through the real assembler: a direct
    ``ScopeFrame(0, 0, 65_000, 100_000, …, False)`` would mean edges
    65–100 kHz, a valid window that never raised.
    """
    from rigplane.core.types import bcd_encode
    from rigplane.scope import ScopeAssembler

    source = RadioScopeSource(
        load_rig(Path("rigs") / f"{model}.toml").to_profile(), Writer()
    )
    frames = []
    source.on_frame(frames.append)
    await source.start()
    payload = (
        bytes([1, 1, 0])
        + bcd_encode(65_000)
        + bcd_encode(100_000)
        + b"\x00"
        + bytes(475)
    )
    frame = ScopeAssembler().feed(payload, 0)
    assert frame is not None
    assert (frame.start_freq_hz, frame.end_freq_hz) == (-35_000, 165_000)
    source.feed_frame(frame)
    assert frames[-1].coverage == Coverage(0.0, 165_000)
    assert frames[-1].out_of_range
    assert frames[-1].pixels is None
    await source.stop()


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_out_of_range_center_frame_reaching_below_zero_is_clamped(model):
    """MOR-4566 (review F1): an out-of-range CENTER frame carries
    (center, bandwidth); at VFO 65 kHz with the ±100 kHz preset that is
    (65000, 100000), whose edges reach −35 kHz. feed_frame must not raise:
    the clamped 0…165 kHz coverage is published out of range.
    """
    source = RadioScopeSource(
        load_rig(Path("rigs") / f"{model}.toml").to_profile(), Writer()
    )
    frames = []
    source.on_frame(frames.append)
    await source.start()
    source.feed_frame(ScopeFrame(0, 0, 65_000, 100_000, b"", True))
    assert frames[-1].coverage == Coverage(0.0, 165_000)
    assert frames[-1].out_of_range
    assert frames[-1].pixels is None
    await source.stop()


async def test_frame_fully_below_zero_is_dropped():
    """MOR-4566 (review F1): a frame whose whole window sits below 0 Hz
    has no physical content at all — it is dropped, never published."""
    source = RadioScopeSource(load_rig(Path("rigs/ic705.toml")).to_profile(), Writer())
    frames = []
    source.on_frame(frames.append)
    await source.start()
    source.feed_frame(ScopeFrame(0, 1, -2_000, -1_000, bytes(475), False))
    assert frames == []
    await source.stop()


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_follow_view_reaching_below_zero_is_clamped_at_zero(model):
    """MOR-4566 (review F1): a follow gesture whose half span exceeds the
    VFO (VFO 65 kHz, follow span 250 kHz) resolves to a view clamped at
    the spectrum floor instead of raising the same ValueError the pinned
    window raised before MOR-4566."""
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    writer = Writer()
    writer.frequency = 65_000
    source = RadioScopeSource(profile, writer)
    assert source.resolve_view(FollowView("vfo", 250_000)) == View(0.0, 190_000)


async def test_scroll_c_sweep_extent_expansion_is_clamped_at_zero():
    """MOR-4566 (review F1): the sweep-extent expansion (MOR-4452) of a
    SCROLL-C window sitting on the spectrum floor expands around the
    window's own centre, which can push the start below 0 Hz. The
    expansion is clamped at 0 like the grant instead of raising in
    Coverage."""
    source = RadioScopeSource(load_rig(Path("rigs/ic705.toml")).to_profile(), Writer())
    frames = []
    source.on_frame(frames.append)
    await source.start()
    # A 98.5 kHz window at the floor sits within the 5% sweep-extent
    # tolerance of the 100 kHz preset: it expands to ±50 kHz around its
    # own centre of 49.25 kHz — start −750 Hz without the clamp.
    source.feed_frame(ScopeFrame(0, 2, 0, 98_500, bytes(475), False))
    assert frames[-1].coverage == Coverage(0.0, 99_250)
    assert not frames[-1].out_of_range
    await source.stop()


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_profile_center_span_and_partial(model):
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    writer = Writer()
    source = RadioScopeSource(profile, writer)
    plugin: ScopeSourcePlugin = source
    assert plugin.capabilities().view_modes == ("center",)
    # MOR-4385: choices are published as real VIEW widths — twice the
    # Icom preset, whose numbers are ±half-widths on the CI-V wire.
    assert plugin.capabilities().span_choices_hz == tuple(
        2 * preset for preset in profile.scope_span_presets_hz
    )
    view = View(14_090_000, 14_105_000)
    # A pinned window is covered from ANY VFO position inside it, so the span
    # is picked from the window width (15 kHz -> the 25 kHz preset), not from
    # the VFO's distance to the far edge.
    assert plugin.coverage_for(view) == Coverage(14_075_000, 14_125_000)
    await plugin.set_view(view)
    assert writer.writes[-1] == (14_100_000, 25000, 0)
    wide = View(13_000_000, 15_000_000)
    assert (await plugin.set_view(wide)).coverage == Coverage(13_600_000, 14_600_000)
    writer.frequency = 7_100_000
    assert (await plugin.set_view(FollowView("vfo", 5000))).view == View(
        7_097_500, 7_102_500
    )
    await plugin.start()
    await plugin.stop()
    assert writer.writes[-2:] == [True, False]


@pytest.mark.parametrize(
    "view_width,preset",
    [(100_000, 50_000), (200_000, 100_000), (500_000, 250_000)],
)
@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_icom_span_steps_grant_their_own_preset_coverage(
    model, view_width, preset
):
    """MOR-4385: stepping a span choice grants exactly that view width,
    sends the radio the matching preset (its own ±half-width), and the
    granted coverage equals the view — so frames at that preset cover
    the whole view and no native bins are cropped away.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    writer = Writer()
    source = RadioScopeSource(profile, writer)
    granted = await source.set_view(FollowView("vfo", view_width))
    half = view_width / 2
    assert granted.view == View(14_100_000 - half, 14_100_000 + half)
    assert granted.coverage == Coverage(14_100_000 - half, 14_100_000 + half)
    assert writer.writes[-1] == (14_100_000, preset, 0)


_FULL_WIDTH_TOML = """
[scope]
span_presets_hz = [2500, 5000, 10000]
span_preset_semantics = "full_width"
"""


async def test_full_width_semantics_profile_grants_half_of_each_preset(tmp_path):
    """A profile whose presets are full display widths (no shipped radio
    declares this today) keeps the historical full-width behaviour:
    choices are the presets themselves and coverage is center ± preset/2.
    """
    from test_rig_loader import _MINIMAL_TOML, _write_toml

    path = _write_toml(tmp_path, _MINIMAL_TOML + _FULL_WIDTH_TOML)
    profile = load_rig(path).to_profile()
    writer = Writer()
    source = RadioScopeSource(profile, writer)
    assert source.capabilities().span_choices_hz == (2500, 5000, 10000)
    granted = await source.set_view(FollowView("vfo", 5000))
    assert granted.view == View(14_097_500, 14_102_500)
    assert granted.coverage == Coverage(14_097_500, 14_102_500)
    assert writer.writes[-1] == (14_100_000, 5000, 0)
    wide = await source.set_view(FollowView("vfo", 9000))
    assert wide.coverage == Coverage(14_095_000, 14_105_000)
    assert writer.writes[-1] == (14_100_000, 10000, 0)


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_streamed_scope_mode_change_is_reported_once_per_switch(model):
    """MOR-4451: the frame stream is where a scope-mode switch becomes
    visible (UI click or front panel); the source reports each change with
    the receiver, after the first frame of the new mode was handed on."""
    changes = []
    frames = []
    source = RadioScopeSource(
        load_rig(Path("rigs") / f"{model}.toml").to_profile(),
        Writer(),
        on_mode_change=lambda receiver, mode: changes.append(
            (receiver, mode, len(frames))
        ),
    )
    source.on_frame(frames.append)
    await source.start()
    source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
    source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
    assert changes == []  # first frame and an unchanged mode are no change
    source.feed_frame(ScopeFrame(0, 1, 14_000_000, 14_100_000, bytes(475), False))
    source.feed_frame(ScopeFrame(0, 1, 14_000_000, 14_100_000, bytes(475), False))
    assert changes == [(0, 1, 3)]
    source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
    assert changes == [(0, 1, 3), (0, 0, 5)]
    await source.stop()
    await source.start()
    source.feed_frame(ScopeFrame(0, 1, 14_000_000, 14_100_000, bytes(475), False))
    assert len(changes) == 2  # a new stream starts without a remembered mode


async def test_native_frame_and_unsubscribe():
    source = RadioScopeSource(load_rig(Path("rigs/ic7300.toml")).to_profile(), Writer())
    frames = []
    unsubscribe = source.on_frame(frames.append)
    await source.start()
    source.feed_frame(ScopeFrame(0, 1, 14_010_000, 14_040_000, b"\x01\x02", False))
    assert frames[-1].coverage == Coverage(14_010_000, 14_040_000)
    assert frames[-1].pixels == b"\x01\x02"
    unsubscribe()
    source.feed_frame(ScopeFrame(0, 1, 14_010_000, 14_040_000, b"", True))
    assert len(frames) == 1
    await source.stop()


@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_granted_preset_frame_uses_every_native_bin(model):
    """MOR-4385: a frame at the granted preset's own coverage (the CI-V
    waveform contract: end - start == 2 x span) covers the whole granted
    view — every native bin lands inside the view, nothing is cropped or
    stretched by the projection.
    """
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    writer = Writer()
    source = RadioScopeSource(
        load_rig(Path("rigs") / f"{model}.toml").to_profile(), writer
    )
    encoded = []

    def encode(frame):
        encoded.append(frame)
        return b"frame"

    hub = ScopeHub(encoder=encode)
    hub.register("radio", source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        assert writer.writes[-1] == (14_100_000, 50_000, 0)
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        frame = encoded[-1]
        assert (frame.view_start_hz, frame.view_end_hz) == (14_050_000, 14_150_000)
        assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
            14_050_000,
            14_150_000,
        )
        assert frame.width == 475
        assert frame.pixels is not None and len(frame.pixels) == 475
    finally:
        await sub.close()


@pytest.mark.parametrize(
    "model,reported_half_hz,preset_half_hz",
    [
        # MOR-4452: at the ±50 kHz span preset the radio's SCROLL-C wave
        # reports its sweep extent (±49.25 kHz of points), not the display
        # width. The wire view must still be the preset's ±50 kHz, exactly
        # as CENTER mode synthesises it from centre + span.
        ("ic705", 49_250, 50_000),
        ("ic7300", 49_250, 50_000),
        # A full_width profile: the 96 kHz preset reported as 94.56 kHz.
        ("g7250", 47_280, 48_000),
    ],
)
async def test_scroll_c_sweep_extent_expands_to_the_span_preset(
    model, reported_half_hz, preset_half_hz
):
    from rigplane.core.types import bcd_encode
    from rigplane.scope import ScopeAssembler
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription
    from rigplane.web.protocol import (
        decode_scope_frame_v2,
        encode_scope_frame_v2,
    )

    writer = Writer()
    source = RadioScopeSource(
        load_rig(Path("rigs") / f"{model}.toml").to_profile(), writer
    )
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register("radio", source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", preset_half_hz * 2), 475, 20)
    )
    try:
        center = writer.frequency
        payload = (
            bytes([1, 1, 2])
            + bcd_encode(center - reported_half_hz)
            + bcd_encode(center + reported_half_hz)
            + b"\x00"
            + bytes(475)
        )
        frame = ScopeAssembler().feed(payload, 0)
        assert frame is not None and frame.mode == 2
        source.feed_frame(frame)
        _grant, data = await sub.receive_delivery()
        wire = decode_scope_frame_v2(data)
        assert (wire.view_start_hz, wire.view_end_hz) == (
            center - preset_half_hz,
            center + preset_half_hz,
        )
        assert (wire.coverage_start_hz, wire.coverage_end_hz) == (
            center - preset_half_hz,
            center + preset_half_hz,
        )
        assert wire.pixels is not None and len(wire.pixels) == 475
    finally:
        await sub.close()


@pytest.mark.parametrize("mode", [1, 3])
async def test_edge_mode_window_is_reported_verbatim(mode):
    """MOR-4452: FIX/SCROLL-F windows are edge-programmed, not span
    presets — a reported 98.5 kHz window stays 98.5 kHz (the honest
    width), never snapped to a span preset."""
    from rigplane.core.types import bcd_encode
    from rigplane.scope import ScopeAssembler

    source = RadioScopeSource(load_rig(Path("rigs/ic705.toml")).to_profile(), Writer())
    frames = []
    source.on_frame(frames.append)
    await source.start()
    payload = (
        bytes([1, 1, mode])
        + bcd_encode(14_050_750)
        + bcd_encode(14_149_250)
        + b"\x00"
        + bytes(475)
    )
    frame = ScopeAssembler().feed(payload, 0)
    assert frame is not None
    source.feed_frame(frame)
    assert frames[-1].coverage == Coverage(14_050_750, 14_149_250)
    await source.stop()


async def test_scroll_c_window_far_from_any_preset_is_reported_verbatim():
    """MOR-4452: only a sweep extent just below a preset expands; a
    SCROLL-C window far from every preset keeps its reported width."""
    from rigplane.core.types import bcd_encode
    from rigplane.scope import ScopeAssembler

    source = RadioScopeSource(load_rig(Path("rigs/ic705.toml")).to_profile(), Writer())
    frames = []
    source.on_frame(frames.append)
    await source.start()
    payload = (
        bytes([1, 1, 2])
        + bcd_encode(14_025_000)
        + bcd_encode(14_175_000)
        + b"\x00"
        + bytes(475)
    )
    frame = ScopeAssembler().feed(payload, 0)
    assert frame is not None
    source.feed_frame(frame)
    assert frames[-1].coverage == Coverage(14_025_000, 14_175_000)
    await source.stop()


@pytest.mark.parametrize(
    "mode,first,last,expected",
    [
        (0, 14_100_000, 2500, Coverage(14_097_500, 14_102_500)),
        (1, 14_097_500, 14_102_500, Coverage(14_097_500, 14_102_500)),
    ],
)
async def test_real_assembler_oor_routes_through_hub(mode, first, last, expected):
    from rigplane.core.types import bcd_encode
    from rigplane.scope import ScopeAssembler
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    writer = Writer()
    source = RadioScopeSource(load_rig(Path("rigs/ic7300.toml")).to_profile(), writer)
    encoded = []

    def encode(frame):
        encoded.append(frame)
        return b"frame"

    hub = ScopeHub(encoder=encode)
    hub.register("radio", source)
    sub = await hub.subscribe(
        Subscription("radio", 0, View(14_095_000, 14_105_000), 8, 20)
    )
    try:
        payload = bytes([1, 1, mode]) + bcd_encode(first) + bcd_encode(last) + b"\x01"
        frame = ScopeAssembler().feed(payload, 0)
        assert frame is not None
        source.feed_frame(frame)
        assert await sub.receive() == b"frame"
        assert encoded[-1].receiver == 0
        assert encoded[-1].out_of_range
        assert encoded[-1].pixels is None
        assert hub.health("radio", 0).coverage == expected
    finally:
        await sub.close()
    assert writer.writes[-1] is False


async def test_failed_output_off_can_be_retried():
    class FlakyWriter(Writer):
        async def set_output(self, enabled, *, release=True):
            self.writes.append(enabled)
            if not enabled and self.writes.count(False) == 1:
                raise RuntimeError("output-off failed")

    writer = FlakyWriter()
    source = RadioScopeSource(load_rig(Path("rigs/ic7300.toml")).to_profile(), writer)
    await source.start()
    with pytest.raises(RuntimeError, match="output-off failed"):
        await source.stop()
    await source.stop()
    assert writer.writes == [True, False, False]


async def test_failed_start_and_failed_rollback_preserve_output_off_retry():
    class AppliedWriter(Writer):
        def __init__(self):
            super().__init__()
            self.output = False

        async def set_output(self, enabled, *, release=True):
            self.writes.append(enabled)
            if enabled:
                self.output = True
                raise RuntimeError("enable reply lost")
            if self.writes.count(False) == 1:
                raise RuntimeError("disable reply lost")
            self.output = False

    writer = AppliedWriter()
    source = RadioScopeSource(load_rig(Path("rigs/ic7300.toml")).to_profile(), writer)
    with pytest.raises(RuntimeError, match="disable reply lost"):
        await source.start()
    await source.stop()
    assert writer.writes == [True, False, False]
    assert not writer.output


@pytest.mark.parametrize("model,width", [("ic7300", 475), ("ic7610", 689)])
async def test_native_width_is_observed_from_frames(model, width):
    source = RadioScopeSource(
        load_rig(Path("rigs") / f"{model}.toml").to_profile(), Writer()
    )
    assert source.capabilities().native_width_for(0) is None
    await source.start()
    source.feed_frame(
        ScopeFrame(0, 0, 14_090_000, 14_110_000, bytes([160]) * width, False)
    )
    assert source.capabilities().native_width_for(0) == width
    source.feed_frame(ScopeFrame(0, 1, 14_090_000, 14_110_000, b"", True))
    assert source.capabilities().native_width_for(0) == width
    source.feed_frame(
        ScopeFrame(0, 0, 14_090_000, 14_110_000, bytes([160]) * (width + 11), False)
    )
    assert source.capabilities().native_width_for(0) == width + 11
    await source.stop()


async def test_fixed_edges_are_negotiated_from_profile_data():
    class FixedWriter(Writer):
        async def set_fixed(self, fixed_edge, receiver):
            self.writes.append((fixed_edge, receiver))

    from rigplane.core.types import ScopeFixedEdge

    profile = load_rig(Path("rigs/ic7610.toml")).to_profile()
    writer = FixedWriter()
    source = RadioScopeSource(profile, writer)
    request = View(14_050_000, 14_150_000)
    grant = await source.set_view(request, 0)
    assert "fixed" in source.capabilities().view_modes
    assert grant.coverage == Coverage(request.start_hz, request.end_hz)
    assert writer.writes[-1] == (ScopeFixedEdge(6, 1, 14_050_000, 14_150_000), 0)
    # The 11 MHz range boundary crosses two profile entries.
    request = View(10_950_000, 11_050_000)
    await source.set_view(request, 0)
    assert isinstance(writer.writes[-1][0], float)


async def test_fixed_edge_quantization_is_profile_data():
    class FixedWriter(Writer):
        async def set_fixed(self, fixed_edge, receiver):
            self.writes.append((fixed_edge, receiver))

    from rigplane.core.types import ScopeFixedEdge

    writer = FixedWriter()
    source = RadioScopeSource(load_rig(Path("rigs/ic7610.toml")).to_profile(), writer)
    request = View(14_050_123, 14_150_567)
    grant = await source.set_view(request, 0)
    assert writer.writes[-1] == (ScopeFixedEdge(6, 1, 14_050_000, 14_151_000), 0)
    assert grant.coverage == Coverage(14_050_000, 14_151_000)


async def test_fixed_views_on_two_receivers_use_distinct_profile_slots():
    class FixedWriter(Writer):
        async def set_fixed(self, edges, receiver):
            self.writes.append((edges, receiver))

    writer = FixedWriter()
    source = RadioScopeSource(load_rig(Path("rigs/ic7610.toml")).to_profile(), writer)
    await source.set_view(View(14_050_000, 14_150_000), 0)
    await source.set_view(View(14_150_000, 14_250_000), 1)
    assert [(value.edge, receiver) for value, receiver in writer.writes] == [
        (1, 0),
        (2, 1),
    ]


async def test_off_band_fixed_request_uses_center_uncovered_fallback():
    class FixedWriter(Writer):
        async def set_fixed(self, edges, receiver):
            self.writes.append((edges, receiver))

    writer = FixedWriter()
    source = RadioScopeSource(load_rig(Path("rigs/ic7610.toml")).to_profile(), writer)
    grant = await source.set_view(View(7_050_000, 7_150_000), 0)
    assert grant.coverage == Coverage(13_600_000, 14_600_000)
    assert writer.writes[-1] == (14_100_000, 500000, 0)


class _SimRadio:
    """In-test stand-in for the radio behind a ScopeSession.

    MOR-4385 B2: tests mutate ``span_index``/``frequency``/``fixed``
    directly — never through Core — to model a front-panel change,
    another controller, or another Core on the same radio.
    """

    def __init__(self, profile, *, start_span_hz=250_000):
        self.presets = profile.scope_span_presets_hz
        self.span_index = self.presets.index(start_span_hz)
        self.frequency = 14_100_000
        self.mode = 0
        self.fixed_edges = (14_200_000, 14_300_000)
        self.writes: list = []

    async def read(self):
        from rigplane.runtime.scope_session import ScopeState

        return ScopeState(False, True, self.mode, self.span_index, 1)

    async def write(self, name, value, receiver):
        self.writes.append((name, value, receiver))
        if name == "span":
            self.span_index = value
        elif name == "mode":
            self.mode = value
        elif name == "fixed_edge":
            self.fixed_edges = (value.start_hz, value.end_hz)

    async def read_fixed(self, range_index, edge):
        from rigplane.core.types import ScopeFixedEdge

        start_hz, end_hz = self.fixed_edges
        return ScopeFixedEdge(range_index, edge, start_hz, end_hz)

    def tuned(self, receiver):
        return float(self.frequency)


def _sim_session(sim, profile):
    from rigplane.runtime.scope_session import ScopeSession

    return ScopeSession(
        sim.read,
        sim.write,
        sim.read_fixed,
        None,
        sim.tuned,
        spans=profile.scope_span_presets_hz,
        ready=True,
    )


def _sim_hub(source):
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription as _Subscription

    encoded = []

    def encode(frame):
        encoded.append(frame)
        return b"frame"

    hub = ScopeHub(encoder=encode)
    hub.register("radio", source)
    return hub, encoded, _Subscription


@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_external_span_change_is_adopted_without_writes(model):
    """MOR-4385 B2: another controller moves the radio ±50k → ±100k.

    The SPAN label shows the radio's ±100k value; MOR-4392 keeps the
    granted view on our own ±50k requested window while the coverage
    stays the truthful native ±100k — and Core writes nothing back
    (no loop).
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        assert sim.writes
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        first = encoded[-1]
        assert (first.view_start_hz, first.view_end_hz) == (14_050_000, 14_150_000)
        assert (first.coverage_start_hz, first.coverage_end_hz) == (
            14_050_000,
            14_150_000,
        )
        sim.writes.clear()
        new_index = profile.scope_span_presets_hz.index(100_000)
        sim.span_index = new_index
        session.observe("span", new_index, 0)
        source.feed_frame(ScopeFrame(0, 0, 14_000_000, 14_200_000, bytes(475), False))
        await sub.receive()
        adopted = encoded[-1]
        assert (adopted.view_start_hz, adopted.view_end_hz) == (14_050_000, 14_150_000)
        assert (adopted.coverage_start_hz, adopted.coverage_end_hz) == (
            14_050_000,
            14_150_000,
        )
        assert sub.granted.view == View(14_050_000, 14_150_000)
        assert sub.granted.coverage == Coverage(14_000_000, 14_200_000)
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


@pytest.mark.parametrize("half_width", [2_500, 250_000], ids=["narrow", "wide"])
@pytest.mark.parametrize("receiver", [0, 1])
async def test_receive_only_follow_view_writes_no_viewport(
    tmp_path, receiver, half_width
):
    """A receive-only radio is watched as it is: a follow view of either
    receiver takes the radio's whole window, narrower or wider than the asked
    100 kHz, and only the two flags are written. The example profile is the
    shared helper's IC-9700 with an injected ``[receive_only]`` table, so
    the mechanism keeps its coverage now the IC-7110 is full-control
    (MOR-7138)."""
    profile = _load_receive_only_profile(
        tmp_path,
        "IC-9700",
        allowed=(
            bytes.fromhex("271000"),
            bytes.fromhex("271001"),
            bytes.fromhex("271100"),
            bytes.fromhex("271101"),
        ),
    )
    sim = _SimRadio(profile, start_span_hz=half_width)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    request = Subscription("radio", receiver, FollowView("vfo", 100_000), 475, 20)
    sub = await hub.subscribe(request)
    window = (14_100_000 - half_width, 14_100_000 + half_width)
    second = None
    try:
        source.feed_frame(ScopeFrame(receiver, 0, *window, bytes(475), False))
        await sub.receive()
        frame = encoded[-1]
        assert (frame.view_start_hz, frame.view_end_hz) == window
        assert (frame.coverage_start_hz, frame.coverage_end_hz) == window

        second = await hub.subscribe(request)
        assert (second.granted.view.start_hz, second.granted.view.end_hz) == window
    finally:
        await sub.close()
        if second is not None:
            await second.close()
    await session.flush_pending_restore()
    assert not session.restoring
    assert {name for name, _, _ in sim.writes} <= {"scope_on", "output_on"}


@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_external_centre_change_is_adopted_without_writes(model):
    """MOR-4385 B2: the radio retunes behind our back while Core's VFO
    reading is still stale — the granted view still follows the frames
    the radio actually streams, with no writes back.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        source.feed_frame(ScopeFrame(0, 0, 14_150_000, 14_250_000, bytes(475), False))
        await sub.receive()
        adopted = encoded[-1]
        assert (adopted.view_start_hz, adopted.view_end_hz) == (14_150_000, 14_250_000)
        assert (adopted.coverage_start_hz, adopted.coverage_end_hz) == (
            14_150_000,
            14_250_000,
        )
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


async def test_external_vfo_change_is_adopted_without_writes():
    """MOR-4385 B2: the radio VFO moves and Core's reading caught up —
    the granted view follows the new centre (here the ±50k requested
    window coincides with the native coverage) and Core writes
    nothing (MOR-4392 keeps the coverage truthful).
    """
    profile = load_rig(Path("rigs/ic705.toml")).to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        sim.frequency = 14_200_000
        source.feed_frame(ScopeFrame(0, 0, 14_150_000, 14_250_000, bytes(475), False))
        await sub.receive()
        adopted = encoded[-1]
        assert (adopted.view_start_hz, adopted.view_end_hz) == (14_150_000, 14_250_000)
        assert (adopted.coverage_start_hz, adopted.coverage_end_hz) == (
            14_150_000,
            14_250_000,
        )
        assert sub.granted.view == View(14_150_000, 14_250_000)
        assert sub.granted.coverage == Coverage(14_150_000, 14_250_000)
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


async def test_external_fixed_change_is_adopted_without_writes():
    """MOR-4385 B2: the radio's fixed edges change behind our back — the
    grant keeps the user's crop, covers it with no hatch, and Core
    writes nothing back.
    """
    from rigplane.core.types import ScopeFixedEdge

    profile = load_rig(Path("rigs/ic7610.toml")).to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, View(14_180_000, 14_200_000), 475, 20)
    )
    try:
        assert ("mode", 1, 0) in sim.writes
        source.feed_frame(ScopeFrame(0, 1, 14_180_000, 14_200_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        new_edges = ScopeFixedEdge(6, 1, 14_180_000, 14_320_000)
        sim.fixed_edges = (new_edges.start_hz, new_edges.end_hz)
        session.observe("fixed_edge", new_edges, 0)
        source.feed_frame(ScopeFrame(0, 1, 14_180_000, 14_320_000, bytes(475), False))
        await sub.receive()
        adopted = encoded[-1]
        assert (adopted.view_start_hz, adopted.view_end_hz) == (14_180_000, 14_200_000)
        assert (adopted.coverage_start_hz, adopted.coverage_end_hz) == (
            14_180_000,
            14_200_000,
        )
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


async def test_observed_external_span_is_adopted_never_reasserted():
    """MOR-4385 B2: a radio-reported span differing from our last write
    becomes the desired state — reconcile never writes our stale span.
    """
    profile = load_rig(Path("rigs/ic705.toml")).to_profile()
    sim = _SimRadio(profile, start_span_hz=100_000)
    session = _sim_session(sim, profile)
    await session.set_output(True)
    await session.set_center(14_100_000, 50_000, 0)
    assert ("span", profile.scope_span_presets_hz.index(50_000), 0) in sim.writes
    sim.writes.clear()
    new_index = profile.scope_span_presets_hz.index(100_000)
    sim.span_index = new_index
    session.observe("span", new_index, 0)
    await session.reconcile()
    assert sim.writes == []
    assert session.observed is not None and session.observed.span == new_index


@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_follow_grant_is_requested_window_cropped_to_native(model):
    """MOR-4392: a ±25k follow request inside ±100k native coverage
    grants the ±25k window centred on the tuned frequency — never the
    native coverage itself. The coverage stays the truthful native
    ±100k and the encoded frame covers the requested window.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_000_000, 14_200_000, bytes(475), False))
        await sub.receive()
        frame = encoded[-1]
        assert (frame.view_start_hz, frame.view_end_hz) == (14_075_000, 14_125_000)
        assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
            14_075_000,
            14_125_000,
        )
        assert frame.width == 475
        assert frame.pixels is not None and len(frame.pixels) == 475
        assert sub.granted.view == View(14_075_000, 14_125_000)
        assert sub.granted.coverage == Coverage(14_000_000, 14_200_000)
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_external_narrowing_clips_follow_view_without_writes(model):
    """MOR-4392: the radio narrows behind our back (±100k → ±10k) —
    the follow grant becomes the clipped intersection and Core writes
    nothing back (MOR-4385 adoption, no loop).
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_000_000, 14_200_000, bytes(475), False))
        await sub.receive()
        assert sub.granted.view == View(14_075_000, 14_125_000)
        sim.writes.clear()
        narrow_index = profile.scope_span_presets_hz.index(10_000)
        sim.span_index = narrow_index
        session.observe("span", narrow_index, 0)
        source.feed_frame(ScopeFrame(0, 0, 14_090_000, 14_110_000, bytes(475), False))
        await sub.receive()
        narrowed = encoded[-1]
        assert (narrowed.view_start_hz, narrowed.view_end_hz) == (
            14_090_000,
            14_110_000,
        )
        assert (narrowed.coverage_start_hz, narrowed.coverage_end_hz) == (
            14_090_000,
            14_110_000,
        )
        assert sub.granted.view == View(14_090_000, 14_110_000)
        assert sub.granted.coverage == Coverage(14_090_000, 14_110_000)
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic7610", "ic7300"])
async def test_follow_span_gesture_in_observed_fix_writes_nothing(model):
    """MOR-4392 round 2: the radio is in FIX (observed mode 1) — a
    follow zoom/span gesture is a client crop (MOR-4387), never a mode
    change. Zero 0x14/0x15 writes; the grant IS the fixed window
    (MOR-4451: the panorama stands still) and the hub regrants it per
    frame against the live fixed window.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        assert sim.writes
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        # External FIX entry (front panel): adopted, nothing written back.
        sim.writes.clear()
        sim.mode = 1
        session.observe("mode", 1, 0)
        await session.reconcile()
        assert sim.writes == []
        assert session.observed is not None and session.observed.mode == 1
        # The FIX window streams before the gesture, so the grant is
        # already the fixed window at subscribe time (no stale wide grant).
        source.feed_frame(ScopeFrame(0, 1, 14_050_000, 14_200_000, bytes(475), False))
        await sub.receive()
        assert sub.granted.view == View(14_050_000, 14_200_000)
        # A follow span gesture inside FIX writes nothing at all and
        # grants the same fixed window (set_view fixed branch agrees).
        grant = await source.set_view(FollowView("vfo", 50_000), 0)
        assert grant.view == View(14_050_000, 14_200_000)
        assert grant.coverage == Coverage(14_050_000, 14_200_000)
        assert sim.writes == []
        # ...and a hub resubscribe (the real gesture path) is equally quiet.
        gesture = await hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20)
        )
        try:
            assert sim.writes == []
            assert gesture.granted.view == View(14_050_000, 14_200_000)
            # Gate round 1: the granted coverage is the truthful native
            # (fixed) window, matching every per-frame regrant.
            assert gesture.granted.coverage == Coverage(14_050_000, 14_200_000)
        finally:
            await gesture.close()
    finally:
        await sub.close()


async def test_observed_external_fix_mode_is_adopted_never_reasserted():
    """MOR-4392 round 2: a radio-reported FIX mode differing from our
    last CENTER write becomes the desired state — reconcile never writes
    our stale mode back (mirrors the MOR-4385 span adoption test).
    """
    profile = load_rig(Path("rigs/ic705.toml")).to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    await session.set_output(True)
    await session.set_center(14_100_000, 50_000, 0)
    assert ("span", profile.scope_span_presets_hz.index(50_000), 0) in sim.writes
    sim.writes.clear()
    sim.mode = 1
    session.observe("mode", 1, 0)
    await session.reconcile()
    assert sim.writes == []
    assert session.observed is not None and session.observed.mode == 1


@pytest.mark.parametrize("model", ["ic7610", "ic7300"])
async def test_fix_transitions_reresolve_follow_grant_per_frame(model):
    """MOR-4392 round 2: CTR→FIX→CTR re-resolves the follow grant per
    frame — the fixed window itself in FIX (MOR-4451: the panorama
    stands still), the requested view in CENTER — with zero radio
    writes after the initial CENTER subscribe and no resubscribe for
    the grant to follow.

    WHY the FIX leg grants the fixed window rather than the
    VFO-centred request: in a radio-owned-window mode the radio, not
    the VFO, defines the view. ce63874ad granted 14_050_000–14_150_000
    while the fixed window was 14_000_000–14_100_000 — past the
    streamed window, over bins the radio never sent — so the panorama
    moved with the VFO in FIX (owner build 7, real IC-705). A later fix
    must not flip this back to the requested view.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_000_000, 14_200_000, bytes(475), False))
        await sub.receive()
        assert sub.granted.view == View(14_050_000, 14_150_000)
        assert sub.granted.coverage == Coverage(14_000_000, 14_200_000)
        sim.writes.clear()
        # CTR → FIX behind our back: adopt, then stream the fixed window.
        sim.mode = 1
        session.observe("mode", 1, 0)
        source.feed_frame(ScopeFrame(0, 1, 14_000_000, 14_100_000, bytes(475), False))
        await sub.receive()
        fixed = encoded[-1]
        assert (fixed.view_start_hz, fixed.view_end_hz) == (14_000_000, 14_100_000)
        assert (fixed.coverage_start_hz, fixed.coverage_end_hz) == (
            14_000_000,
            14_100_000,
        )
        assert sub.granted.view == View(14_000_000, 14_100_000)
        assert sub.granted.coverage == Coverage(14_000_000, 14_100_000)
        # A follow span gesture inside FIX writes nothing and the
        # set_view fixed branch grants the same fixed window.
        gesture = await hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20)
        )
        try:
            assert sim.writes == []
            assert gesture.granted.view == View(14_000_000, 14_100_000)
            assert gesture.granted.coverage == Coverage(14_000_000, 14_100_000)
        finally:
            await gesture.close()
        # FIX → CTR behind our back: the same subscription follows.
        sim.mode = 0
        session.observe("mode", 0, 0)
        source.feed_frame(ScopeFrame(0, 0, 14_000_000, 14_200_000, bytes(475), False))
        await sub.receive()
        back = encoded[-1]
        assert (back.view_start_hz, back.view_end_hz) == (14_050_000, 14_150_000)
        assert (back.coverage_start_hz, back.coverage_end_hz) == (
            14_050_000,
            14_150_000,
        )
        assert sub.granted.view == View(14_050_000, 14_150_000)
        assert sub.granted.coverage == Coverage(14_000_000, 14_200_000)
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


async def test_scope_region_recaptures_within_frames_after_mode_changes():
    """MOR-4392 round 2 (MOR-4345 pattern): after CTR→FIX→CTR the
    published scope region is current again within 3 frames each way —
    view clipped to the fixed window in FIX, to native in CENTER.
    """
    profile = load_rig(Path("rigs/ic7610.toml")).to_profile()
    sim = _SimRadio(profile)
    sim.frequency = 14_250_000
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, _, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        fixed_native = Coverage(14_200_000, 14_300_000)
        center_native = Coverage(14_150_000, 14_350_000)

        async def recaptured(
            view: View, coverage: Coverage, natives: list[Coverage], mode: int
        ) -> bool:
            for native in natives[:3]:
                source.feed_frame(
                    ScopeFrame(
                        0, mode, native.start_hz, native.end_hz, bytes(475), False
                    )
                )
                await sub.receive()
                if sub.granted.view == view and sub.granted.coverage == coverage:
                    return True
            return False

        source.feed_frame(ScopeFrame(0, 0, 14_150_000, 14_350_000, bytes(475), False))
        await sub.receive()
        assert sub.granted.view == View(14_200_000, 14_300_000)
        sim.writes.clear()
        sim.mode = 1
        session.observe("mode", 1, 0)
        assert await recaptured(
            View(14_200_000, 14_300_000),
            fixed_native,
            [fixed_native] * 3,
            1,
        )
        sim.mode = 0
        session.observe("mode", 0, 0)
        assert await recaptured(
            View(14_200_000, 14_300_000),
            center_native,
            [center_native] * 3,
            0,
        )
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7300"])
async def test_follow_resubscribe_writes_only_on_preset_change(model):
    """MOR-4392: re-subscribing with a new follow spanHz writes the
    radio only when ``_center_span`` picks a different preset — the
    existing ScopeSession suppression, no new cache.

    IC-705/7300 presets are ±half-widths, so 500k and 250k both need
    preset 250000 (no write on that step) while 200k/100k/50k each
    step down to 100000/50000/25000 (one span write each).
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile, start_span_hz=500_000)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, _, Subscription = _sim_hub(source)
    subs = []
    try:
        deltas = []
        for span_hz in (500_000, 250_000, 200_000, 100_000, 50_000):
            before = [w for w in sim.writes if w[0] == "span"]
            subs.append(
                await hub.subscribe(
                    Subscription("radio", 0, FollowView("vfo", span_hz), 475, 20)
                )
            )
            after = [w for w in sim.writes if w[0] == "span"]
            deltas.append(len(after) - len(before))
        assert deltas == [1, 0, 1, 1, 1]
    finally:
        for sub in subs:
            await sub.close()


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_offset_native_keeps_follow_view_width_and_centre(model):
    """MOR-4451: the VFO moves while the radio still streams the older
    coverage — a native merely OFFSET (same width, shifted by 6 kHz)
    keeps the follow view's width AND centre (VFO). Only a truly
    NARROWER native clips (MOR-4385 adoption).
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    source = RadioScopeSource(profile, Writer())
    requested = View(14_075_000, 14_125_000)
    offset = Coverage(14_081_000, 14_131_000)
    assert source.resolve_follow(FollowView("vfo", 50_000), offset, 0) == requested
    narrower = Coverage(14_090_000, 14_110_000)
    assert source.resolve_follow(FollowView("vfo", 50_000), narrower, 0) == View(
        14_090_000, 14_110_000
    )


@pytest.mark.parametrize("model", ["ic7300", "ic705"])
async def test_offset_frame_wires_requested_view_with_reduced_coverage(model):
    """MOR-4451 (hub): a frame whose native coverage lags the VFO by
    6 kHz wires the full requested view with the intersected coverage —
    the grant keeps the requested width/centre and the truthful native.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_081_000, 14_131_000, bytes(475), False))
        await sub.receive()
        wired = encoded[-1]
        assert (wired.view_start_hz, wired.view_end_hz) == (
            14_075_000,
            14_125_000,
        )
        assert (wired.coverage_start_hz, wired.coverage_end_hz) == (
            14_081_000,
            14_125_000,
        )
        assert sub.granted.view == View(14_075_000, 14_125_000)
        assert sub.granted.coverage == Coverage(14_081_000, 14_131_000)
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_fix_follow_grant_is_the_fixed_window_at_any_vfo(model):
    """MOR-4451: in FIX the panorama stands still — the hub's per-frame
    follow regrant IS the radio's fixed window at every VFO position
    (mid-window and near its edges), the wire frame carries the fixed
    window, and Core writes nothing back.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        fixed = Coverage(14_200_000, 14_300_000)
        source.feed_frame(ScopeFrame(0, 0, 14_150_000, 14_250_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        # CTR → FIX behind our back: adopt, then stream the fixed window
        # while the VFO walks across it (ArrowRight holds).
        sim.mode = 1
        session.observe("mode", 1, 0)
        for vfo in (14_200_000, 14_231_000, 14_299_000):
            sim.frequency = vfo
            source.feed_frame(
                ScopeFrame(0, 1, fixed.start_hz, fixed.end_hz, bytes(475), False)
            )
            await sub.receive()
            frame = encoded[-1]
            assert (frame.view_start_hz, frame.view_end_hz) == (
                fixed.start_hz,
                fixed.end_hz,
            )
            assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
                fixed.start_hz,
                fixed.end_hz,
            )
            assert sub.granted.view == View(fixed.start_hz, fixed.end_hz)
            assert sub.granted.coverage == fixed
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_scroll_c_follows_radio_scrolled_window_per_frame(model):
    """MOR-4451: in SCROLL-C the radio moves its own edges — the hub's
    per-frame follow regrant IS the window the frames report, across a
    radio edge shift.

    Frames report window A while the VFO sits at its edge; the VFO moves
    out and the radio scrolls, so frames report shifted window B: the
    grant is A then B, the coverage is the truthful window each time.
    A follow span gesture inside SCROLL-C writes ONLY the covering span
    preset (#4565: SPAN applies in SCROLL-C) — the grant stays the
    reported window either way.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        # CTR → SCROLL-C behind our back: adopt, then stream the
        # radio-owned window (VFO at its right edge, NOT centred, so a
        # VFO-centred regrant would visibly differ).
        sim.mode = 2
        session.observe("mode", 2, 0)
        await session.reconcile()
        assert sim.writes == []
        window_a = Coverage(14_000_000, 14_100_000)
        source.feed_frame(
            ScopeFrame(0, 2, window_a.start_hz, window_a.end_hz, bytes(475), False)
        )
        await sub.receive()
        assert sub.granted.view == View(window_a.start_hz, window_a.end_hz)
        assert sub.granted.coverage == window_a
        # The VFO leaves the window; the radio scrolls its edges and
        # frames report shifted window B (VFO inside, not centred).
        sim.frequency = 14_200_000
        window_b = Coverage(14_130_000, 14_230_000)
        source.feed_frame(
            ScopeFrame(0, 2, window_b.start_hz, window_b.end_hz, bytes(475), False)
        )
        await sub.receive()
        shifted = encoded[-1]
        assert (shifted.view_start_hz, shifted.view_end_hz) == (
            window_b.start_hz,
            window_b.end_hz,
        )
        assert (shifted.coverage_start_hz, shifted.coverage_end_hz) == (
            window_b.start_hz,
            window_b.end_hz,
        )
        assert sub.granted.view == View(window_b.start_hz, window_b.end_hz)
        assert sub.granted.coverage == window_b
        # A follow span gesture inside SCROLL-C writes ONLY the covering
        # span preset (#4565) and grants the same scrolled window
        # (set_view family branch agrees).
        grant = await source.set_view(FollowView("vfo", 50_000), 0)
        assert grant.view == View(window_b.start_hz, window_b.end_hz)
        assert grant.coverage == window_b
        assert sim.writes == [("span", profile.scope_span_presets_hz.index(25_000), 0)]
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_scroll_f_follows_radio_reported_window_per_frame(model):
    """MOR-4451: in SCROLL-F the window is the selected EDGE pair — the
    hub's per-frame follow regrant IS the window the frames report,
    across an external edge shift, with zero writes by us.

    Frames report window A; the EDGE selection moves behind our back so
    frames report window B while the VFO sits inside neither centre: the
    grant is A then B and the coverage is the truthful window each time.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        # CTR → SCROLL-F behind our back: adopt, then stream the
        # radio-owned window.
        sim.mode = 3
        session.observe("mode", 3, 0)
        await session.reconcile()
        assert sim.writes == []
        window_a = Coverage(14_000_000, 14_100_000)
        source.feed_frame(
            ScopeFrame(0, 3, window_a.start_hz, window_a.end_hz, bytes(475), False)
        )
        await sub.receive()
        assert sub.granted.view == View(window_a.start_hz, window_a.end_hz)
        assert sub.granted.coverage == window_a
        # The EDGE selection moves behind our back; the VFO moves too, to
        # prove the grant tracks the reported window, not the VFO.
        sim.frequency = 14_200_000
        window_b = Coverage(14_100_000, 14_200_000)
        source.feed_frame(
            ScopeFrame(0, 3, window_b.start_hz, window_b.end_hz, bytes(475), False)
        )
        await sub.receive()
        shifted = encoded[-1]
        assert (shifted.view_start_hz, shifted.view_end_hz) == (
            window_b.start_hz,
            window_b.end_hz,
        )
        assert (shifted.coverage_start_hz, shifted.coverage_end_hz) == (
            window_b.start_hz,
            window_b.end_hz,
        )
        assert sub.granted.view == View(window_b.start_hz, window_b.end_hz)
        assert sub.granted.coverage == window_b
        # A follow span gesture inside SCROLL-F writes nothing and grants
        # the same reported window (set_view fixed branch agrees).
        grant = await source.set_view(FollowView("vfo", 50_000), 0)
        assert grant.view == View(window_b.start_hz, window_b.end_hz)
        assert grant.coverage == window_b
        await session.reconcile()
        assert sim.writes == []
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
@pytest.mark.parametrize("family_mode", [1, 2, 3])
async def test_follow_span_gesture_in_family_mode_writes_span_only_in_scroll_c(
    model, family_mode
):
    """MOR-4451/#4565: SPAN applies in Center and SCROLL-C (CI-V 27 15),
    EDGE number in Fixed and SCROLL-F (27 16). A follow span gesture in
    a radio-owned-window mode therefore writes ONLY the covering span
    preset in SCROLL-C — no 0x14 mode write (the radio stays in
    SCROLL-C), no 27 1E edge write — and nothing at all in FIX and
    SCROLL-F. The grant stays the reported window either way; the
    radio's next frames carry the new edges.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    presets = profile.scope_span_presets_hz
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, encoded, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        sim.writes.clear()
        # External entry into the family mode behind our back: adopted,
        # nothing written back.
        sim.mode = family_mode
        session.observe("mode", family_mode, 0)
        await session.reconcile()
        assert sim.writes == []
        window = Coverage(14_000_000, 14_100_000)
        source.feed_frame(
            ScopeFrame(
                0, family_mode, window.start_hz, window.end_hz, bytes(475), False
            )
        )
        await sub.receive()
        assert sub.granted.view == View(window.start_hz, window.end_hz)
        # Wider then narrower than the subscribed 100 kHz: the covering
        # preset ladder is the CENTER one (smallest preset containing
        # the requested follow width), the write is span-only in
        # SCROLL-C and absent in FIX/SCROLL-F.
        for follow_width, expected_preset in (
            (500_000, 250_000),
            (20_000, 10_000),
        ):
            sim.writes.clear()
            grant = await source.set_view(FollowView("vfo", follow_width), 0)
            assert grant.view == View(window.start_hz, window.end_hz)
            assert grant.coverage == window
            if family_mode == 2:
                assert sim.writes == [("span", presets.index(expected_preset), 0)]
            else:
                assert sim.writes == []
    finally:
        await sub.close()


def _flap_span_once(sim):
    """Make the next span write fail like a link flap mid-write.

    The failure is a RuntimeError — outside the CommandError/TimeoutError
    types ``ScopeSession._put`` handles — so the span key keeps its
    in-flight uncertainty while the desired value stays pending.
    """
    real_write = sim.write
    armed = {"span": False}

    async def flaky_write(name, value, receiver):
        if name == "span" and armed["span"]:
            armed["span"] = False
            raise RuntimeError("simulated link flap mid span write")
        await real_write(name, value, receiver)

    sim.write = flaky_write  # bound by _sim_session below, like sim.read
    return armed


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_4565_center_resubscribe_matching_observed_span_writes_no_span(model):
    """#4565: a covering-preset pick equal to the observed span writes
    nothing — CENTER follow resubscribe.

    Front-panel narrowing is adopted (the session observes the narrower
    preset the radio already shows), then the client resubscribes with a
    follow width covered by exactly that preset. The mode write keeps its
    own logic (already CENTER here); only the span part must be skipped,
    so zero 0x15 writes go out while the grant still covers the request.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    presets = profile.scope_span_presets_hz
    sim = _SimRadio(profile)
    flap = _flap_span_once(sim)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, _, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 500_000), 475, 20)
    )
    try:
        # Decoy write to a wider preset fails mid-write (link flap): the
        # span key stays uncertain with the wider preset still desired.
        flap["span"] = True
        with pytest.raises(RuntimeError, match="link flap"):
            await source.set_view(FollowView("vfo", 900_000), 0)
        # Front panel moves the radio to that same wider preset behind
        # our back: adopted while the key is uncertain, so the session
        # observes it without retiring the pending desire.
        wide_index = presets.index(500_000)
        sim.span_index = wide_index
        session.observe("span", wide_index, 0)
        # The client resubscribes; the covering preset is the observed
        # one, so the resubscribe must not re-assert it on the wire.
        sim.writes.clear()
        resub = await hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 900_000), 475, 20)
        )
        try:
            assert resub.granted.coverage == Coverage(13_600_000, 14_600_000)
            assert [w for w in sim.writes if w[0] == "span"] == []
        finally:
            await resub.close()
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_4565_scroll_c_gesture_matching_observed_span_writes_no_span(model):
    """#4565: a covering-preset pick equal to the observed span writes
    nothing — SCROLL-C span-only gesture.

    Same adoption-then-gesture shape as the CENTER case, through the
    SCROLL-C span-only path (``set_span``): no 0x15 write, and no mode
    write either — the radio stays in SCROLL-C.
    """
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    presets = profile.scope_span_presets_hz
    sim = _SimRadio(profile)
    flap = _flap_span_once(sim)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, _, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        source.feed_frame(ScopeFrame(0, 0, 14_050_000, 14_150_000, bytes(475), False))
        await sub.receive()
        sim.mode = 2
        session.observe("mode", 2, 0)
        window = Coverage(14_075_000, 14_125_000)
        source.feed_frame(
            ScopeFrame(0, 2, window.start_hz, window.end_hz, bytes(475), False)
        )
        await sub.receive()
        # Decoy gesture to a narrower preset fails mid-write; front
        # panel moves the radio to that same preset; the session
        # observes it while the key stays uncertain.
        flap["span"] = True
        with pytest.raises(RuntimeError, match="link flap"):
            await source.set_view(FollowView("vfo", 50_000), 0)
        narrow_index = presets.index(25_000)
        sim.span_index = narrow_index
        session.observe("span", narrow_index, 0)
        # The retry of the same gesture must be fully quiet: the span
        # part is skipped (observed == chosen) and SCROLL-C never takes
        # a mode write.
        sim.writes.clear()
        grant = await source.set_view(FollowView("vfo", 50_000), 0)
        assert grant.view == View(window.start_hz, window.end_hz)
        assert grant.coverage == window
        assert sim.writes == []
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_4565_covering_preset_change_still_writes_once(model):
    """#4565 pin: a covering preset that DIFFERS from the observed span
    still writes exactly one 0x15 (unchanged behaviour)."""
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    presets = profile.scope_span_presets_hz
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    source = RadioScopeSource(profile, session)
    hub, _, Subscription = _sim_hub(source)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        narrow_index = presets.index(25_000)
        sim.span_index = narrow_index
        session.observe("span", narrow_index, 0)
        sim.writes.clear()
        grant = await source.set_view(FollowView("vfo", 200_000), 0)
        assert grant.coverage == Coverage(14_000_000, 14_200_000)
        assert sim.writes == [("span", presets.index(100_000), 0)]
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_4565_unknown_observed_span_writes_once(model):
    """#4565 pin: with no span ever read or observed, the write goes out
    as today — a single 0x15 (and the mode write keeps working)."""
    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile)
    session = _sim_session(sim, profile)
    await session.set_center(14_100_000, 25_000, 0)
    assert ("span", profile.scope_span_presets_hz.index(25_000), 0) in sim.writes
    assert [w for w in sim.writes if w[0] == "span"] == [
        ("span", profile.scope_span_presets_hz.index(25_000), 0)
    ]
    assert ("mode", 0, 0) in sim.writes


# ---------------------------------------------------------------------------
# Span resume after a reconnect (the grace restore remembers the user's
# span; the first returning web follow subscription re-applies it once).
# ---------------------------------------------------------------------------


def _resume_rig(model, *, grace=0):
    """The two real objects — RadioScopeSource over ScopeSession — on a
    fake radio whose own span is the 100 kHz view (50 kHz half-width
    preset) while the user views 200 kHz (100 kHz preset)."""
    from rigplane.runtime.scope_session import ScopeSession

    profile = load_rig(Path("rigs") / f"{model}.toml").to_profile()
    sim = _SimRadio(profile, start_span_hz=50_000)

    async def read_receiver(receiver):
        from rigplane.runtime.scope_session import ScopeState

        # The live per-receiver read: current sim state, so a test
        # mutation of sim.span_index models a front-panel change.
        return ScopeState(False, False, sim.mode, sim.span_index, 1)

    sim.read_receiver = read_receiver
    session = ScopeSession(
        sim.read,
        sim.write,
        sim.read_fixed,
        sim.read_receiver,
        sim.tuned,
        spans=profile.scope_span_presets_hz,
        ready=True,
        disable_grace_seconds=grace,
    )
    source = RadioScopeSource(profile, session)
    hub, _, Subscription = _sim_hub(source)
    return profile, sim, session, hub, Subscription


def _span_writes(sim):
    return [w for w in sim.writes if w[0] == "span"]


async def _restore_after_200k_view(profile, sim, hub, Subscription):
    """Subscribe at the 200 kHz view, then leave: the grace restore puts
    the radio's own 100 kHz view back and the span write is remembered."""
    user = profile.scope_span_presets_hz.index(100_000)
    restored = profile.scope_span_presets_hz.index(50_000)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20)
    )
    assert _span_writes(sim) == [("span", user, 0)]
    await sub.close()
    assert sim.span_index == restored
    sim.writes.clear()
    return user, restored


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_reconnect_after_grace_restore_reapplies_user_span_once(model):
    """The browser drops for longer than the 5 s web grace: the session
    restores the radio's own span and remembers the pair. The returning
    page re-sends its 200 kHz width as context only (requestSeq 0), and
    the session writes the user's span again — exactly once."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    user, restored = await _restore_after_200k_view(profile, sim, hub, Subscription)
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == [("span", user, 0)]
        assert sim.span_index == user
        # Consumed: a second context-only resubscribe writes nothing.
        sim.writes.clear()
        again = await hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
            apply_width=False,
        )
        try:
            assert _span_writes(sim) == []
        finally:
            await again.close()
    finally:
        await back.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_reconnect_after_grace_restore_writes_nothing_when_radio_moved(model):
    """A change on the radio wins: the span was moved on the front panel
    during the gap, so the live read differs from the restored value —
    the memory is dropped and nothing is written."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    moved = profile.scope_span_presets_hz.index(250_000)
    sim.span_index = moved  # front panel, behind Core's back
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == []
        assert sim.span_index == moved
    finally:
        await back.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_other_width_reconnect_consumes_the_memory(model):
    """The first web follow subscription after the restore consumes the
    memory whether it matches or not: another page at a different width
    reconnects first (nothing written), the original page then gets
    nothing either."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    other = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 50_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == []
        original = await hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
            apply_width=False,
        )
        try:
            assert _span_writes(sim) == []
        finally:
            await original.close()
    finally:
        await other.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_reconnect_within_grace_writes_nothing(model):
    """A reconnect inside the 5 s grace cancels the restore: no span was
    put back, nothing is remembered, the context-only width writes
    nothing — the radio simply keeps the user's span."""
    profile, sim, session, hub, Subscription = _resume_rig(model, grace=30)
    user = profile.scope_span_presets_hz.index(100_000)
    sub = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20)
    )
    assert _span_writes(sim) == [("span", user, 0)]
    await sub.close()  # restore now pending on the 30 s grace
    sim.writes.clear()
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == []
        assert sim.span_index == user
    finally:
        await back.close()
    # Do not leave the pending grace task behind for the loop teardown.
    await session.flush_pending_restore()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_explicit_span_request_drops_the_memory(model):
    """An explicit span request (a new requestSeq, i.e. a span write
    through configure) drops the memory: the later context-only
    resubscribe re-applies nothing."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    explicit = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 100_000), 475, 20)
    )
    try:
        sim.writes.clear()
        back = await hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
            apply_width=False,
        )
        try:
            assert _span_writes(sim) == []
        finally:
            await back.close()
    finally:
        await explicit.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_sdk_release_drops_the_memory(model):
    """An SDK release drops the memory: a context-only web resubscribe
    after it re-applies nothing."""
    from rigplane.scope.models import ScopeDemand

    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    await session.set_demand(ScopeDemand(0, 0), owner="sdk")
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == []
    finally:
        await back.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_reapplied_span_is_restored_again_when_viewers_leave(model):
    """The re-applied span goes through the normal configure path, so it
    is captured like any other span: when the viewers leave again the
    radio's own span is restored again — and the cycle can repeat."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    user, restored = await _restore_after_200k_view(profile, sim, hub, Subscription)
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    assert _span_writes(sim) == [("span", user, 0)]
    sim.writes.clear()
    await back.close()
    # Restored a second time, and remembered again.
    assert ("span", restored, 0) in _span_writes(sim)
    assert sim.span_index == restored
    sim.writes.clear()
    third = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == [("span", user, 0)]
    finally:
        await third.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_resume_during_transmit_is_dropped_and_never_written(model):
    """A resume requested while the session transmits writes nothing —
    not even after transmit ends: configure would only park the span in
    the desired set and a later reconcile would write it without looking
    at the radio again, over whatever the operator set meanwhile. The
    memory is consumed like in the other drop paths."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    await session.set_tx(True)
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert _span_writes(sim) == []
        # Transmit ends: the dropped resume must not surface as a late
        # span write from the reconcile that follows.
        await session.set_tx(False)
        assert _span_writes(sim) == []
    finally:
        await back.close()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_radio_report_during_live_read_drops_the_resume(model):
    """A radio report observed while the live read is in flight wins:
    the read still returns the restored span, but the applied span moved,
    so the memory is dropped and nothing is written."""
    import asyncio

    profile, sim, session, hub, Subscription = _resume_rig(model)
    _, restored = await _restore_after_200k_view(profile, sim, hub, Subscription)
    # Seed the per-receiver view so the follow mode probe inside the
    # subscribe below reads nothing; only resume_span's live read then
    # reaches the radio read.
    await session.observed_scope_mode(0)
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    live_read = session._read_receiver

    async def gated_read(receiver):
        read_started.set()
        await release_read.wait()
        return await live_read(receiver)

    session._read_receiver = gated_read
    subscribing = asyncio.create_task(
        hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
            apply_width=False,
        )
    )
    await await_until(read_started.is_set, description="the live read")
    # Front panel moves the span while the live read is in flight; the
    # radio's own span index stays the restored one, so the read still
    # returns it.
    moved = profile.scope_span_presets_hz.index(250_000)
    assert moved != restored
    session.observe("span", moved, 0)
    release_read.set()
    back = await subscribing
    try:
        assert _span_writes(sim) == []
        assert sim.span_index == restored
    finally:
        await back.close()


async def _hold_session_lock(session, held, release):
    """Hold the session lock until ``release`` is set: the resume under
    test waits for the lock in the window this opens."""
    async with session._lock:
        held.set()
        await release.wait()


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_resume_waiting_for_the_lock_loses_to_transmit(model):
    """Transmit that begins while the resume waits for the session lock
    wins: the resumed span is never written — not then, and not by the
    reconcile that runs when transmit ends. The memory is consumed like
    in the other drop paths."""
    import asyncio

    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    # Seed the per-receiver view so the follow mode probe inside the
    # subscribe below reads nothing; only resume_span's live read then
    # reaches the radio read.
    await session.observed_scope_mode(0)
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    read_done = asyncio.Event()
    live_read = session._read_receiver

    async def gated_read(receiver):
        read_started.set()
        await release_read.wait()
        try:
            return await live_read(receiver)
        finally:
            read_done.set()

    session._read_receiver = gated_read
    subscribing = asyncio.create_task(
        hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
            apply_width=False,
        )
    )
    await await_until(read_started.is_set, description="the live read")
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder = asyncio.create_task(_hold_session_lock(session, lock_held, release_lock))
    try:
        await await_until(lock_held.is_set, description="the session lock")
        release_read.set()
        # read_done proves the resume passed its pre-lock checks; the rest
        # of its path to the lock is synchronous, so by the time the poll
        # sees the event the resume waits for the lock. Transmit begins in
        # that window, before the holder lets go.
        await await_until(read_done.is_set, description="the live read result")
        session.notify_tx(True)
        release_lock.set()
        back = await subscribing
        try:
            assert _span_writes(sim) == []
            # Transmit ends: the dropped resume must not surface as a late
            # span write from the reconcile that follows.
            await session.set_tx(False)
            assert _span_writes(sim) == []
        finally:
            await back.close()
    finally:
        release_read.set()
        release_lock.set()
        await holder


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
async def test_resume_waiting_for_the_lock_loses_to_a_radio_report(model):
    """A radio span report that arrives while the resume waits for the
    session lock wins: the report moved the applied span, so the resumed
    span is never written — not then, and not by a later reconcile."""
    import asyncio

    profile, sim, session, hub, Subscription = _resume_rig(model)
    _, restored = await _restore_after_200k_view(profile, sim, hub, Subscription)
    # Seed the per-receiver view so the follow mode probe inside the
    # subscribe below reads nothing; only resume_span's live read then
    # reaches the radio read.
    await session.observed_scope_mode(0)
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    read_done = asyncio.Event()
    live_read = session._read_receiver

    async def gated_read(receiver):
        read_started.set()
        await release_read.wait()
        try:
            return await live_read(receiver)
        finally:
            read_done.set()

    session._read_receiver = gated_read
    subscribing = asyncio.create_task(
        hub.subscribe(
            Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
            apply_width=False,
        )
    )
    await await_until(read_started.is_set, description="the live read")
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder = asyncio.create_task(_hold_session_lock(session, lock_held, release_lock))
    try:
        await await_until(lock_held.is_set, description="the session lock")
        release_read.set()
        await await_until(read_done.is_set, description="the live read result")
        # The radio's own span index stays the restored one, so the live
        # read still returned it; the report moved only Core's applied span.
        moved = profile.scope_span_presets_hz.index(250_000)
        assert moved != restored
        session.observe("span", moved, 0)
        release_lock.set()
        back = await subscribing
        try:
            assert _span_writes(sim) == []
            assert sim.span_index == restored
            # A transmit cycle forces the reconcile that would write a
            # parked span: nothing was parked.
            await session.set_tx(True)
            await session.set_tx(False)
            assert _span_writes(sim) == []
        finally:
            await back.close()
    finally:
        release_read.set()
        release_lock.set()
        await holder


@pytest.mark.parametrize("model", ["ic705", "ic7610"])
@pytest.mark.parametrize("step", ["_set_desired", "_put"])
async def test_transmit_inside_the_resume_write_drops_it(model, step, monkeypatch):
    """Transmit that begins inside the resume's own write — right after the
    desired span is set, or as the write starts — drops the resume for
    good: no span write then, and none after transmit ends."""
    profile, sim, session, hub, Subscription = _resume_rig(model)
    await _restore_after_200k_view(profile, sim, hub, Subscription)
    tx = {"on": False}
    session.tx_probe = lambda: tx["on"]
    set_desired, put = session._set_desired, session._put

    def set_desired_then_transmit(**kwargs):
        set_desired(**kwargs)
        if "span" in kwargs:
            tx["on"] = True

    async def transmit_then_put(name, value, receiver=0):
        if name == "span":
            tx["on"] = True
        await put(name, value, receiver)

    hook = {"_set_desired": set_desired_then_transmit, "_put": transmit_then_put}
    monkeypatch.setattr(session, step, hook[step])
    back = await hub.subscribe(
        Subscription("radio", 0, FollowView("vfo", 200_000), 475, 20),
        apply_width=False,
    )
    try:
        assert tx["on"], "the resume never reached its write"
        assert _span_writes(sim) == []
        # Transmit ends: the dropped resume must not surface as a late
        # span write from the reconcile that follows.
        monkeypatch.undo()
        tx["on"] = False
        await session.set_tx(False)
        assert _span_writes(sim) == []
    finally:
        await back.close()
