from types import SimpleNamespace
import asyncio

import numpy as np
import pytest

from rigplane.audio import fft_scope
from rigplane.audio.scope_source import AudioFftSource, AudioPassband, PcmTap
from rigplane.scope.models import Coverage, FollowView, View


class Tap(PcmTap):
    def __init__(self):
        self.callback = None
        self.releases = 0

    async def acquire(self, callback):
        self.callback = callback

    async def release(self):
        self.callback = None
        self.releases += 1


async def test_zoom_render_width_peak_and_follow_intersection():
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    facts = AudioPassband(14_100_000, -31.25, 31.25, "upper", -600, (575, 625))
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    encoded = []
    hub = ScopeHub(encoder=lambda frame: encoded.append(frame) or b"frame")
    hub.register("audio", source)
    sub = await hub.subscribe(
        Subscription("audio", None, FollowView("vfo", 40), 800, 20)
    )
    passive = await hub.subscribe(
        Subscription("audio", None, FollowView("vfo", 40), 800, 0)
    )
    try:
        samples = np.arange(14400)
        tap.callback(
            (12000 * np.sin(2 * np.pi * 610 * samples / 48000)).astype("<i2").tobytes()
        )
        await asyncio.sleep(0)
        assert encoded[-1].width == sub.granted.width == 800
        # A span narrower than the passband stays on its audio-zero end
        # (MOR-5900); the render's coverage is that view inside the band.
        assert sub.granted.coverage == Coverage(14_099_968.75, 14_100_008.75)
        assert passive.granted.coverage == Coverage(14_099_968.75, 14_100_031.25)
        assert max(encoded[-1].pixels) > 100
    finally:
        await passive.close()
        await sub.close()


@pytest.mark.parametrize("width", [500, 100, 50])
async def test_zoom_cadence_with_production_20ms_chunks(width):
    """Two seconds of 20 ms chunks yield the full ~20 fps zoom cadence."""
    margin = width / 8
    facts = AudioPassband(
        14_100_000,
        -width / 2 - margin,
        width / 2 + margin,
        "upper",
        -600,
        (600 - width / 2, 600 + width / 2),
    )
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        rate = 48000
        chunk = rate // 50  # 20 ms
        samples = np.arange(rate * 3)
        pcm = np.rint(12000 * np.sin(2 * np.pi * 600 * samples / rate)).astype("<i2")
        # One warm-up second fills the FIR/window history; the counted two
        # seconds then measure the steady cadence, not the start-up delay.
        for start in range(0, rate, chunk):
            tap.callback(pcm[start : start + chunk].tobytes())
        frames.clear()
        for start in range(rate, len(pcm), chunk):
            tap.callback(pcm[start : start + chunk].tobytes())
    finally:
        await source.stop()
    # Counted 2 s = 96000 samples; the 20 fps schedule is due every 48000/20 = 2400 input samples at any decimation, so exactly 96000/2400 = 40 frames.
    assert len(frames) == 40, (width, len(frames))


def test_audio_render_keeps_peak_when_column_contains_multiple_samples():
    from rigplane.scope.models import NativeFrame, RenderRequest

    source = AudioFftSource(Tap(), lambda: AudioPassband(1000, 0, 8, "upper"))
    request = RenderRequest(View(1000, 1008), 2)
    rendered = []
    source.set_renders((request,))
    source.on_render(rendered.append)
    native = NativeFrame(
        None, Coverage(1000, 1008), bytes(8), db_per_pixel=1, db_floor=-160
    )
    source._render_spectrum(
        native, np.arange(1000, 1008), [-160, -160, -160, 0, -160, -160, -160, -160]
    )
    assert rendered[0].frame.pixels == bytes([160, 0])


@pytest.mark.parametrize(
    "width,sideband,carrier,tone,offset",
    [
        (50, "upper", -600, 610, 10),
        (100, "upper", -600, 620, 20),
        (500, "upper", -600, 700, 100),
        (2700, "upper", 0, 1000, 1000),
        (2700, "lower", 0, 1000, -1000),
        (500, "lower", 600, 700, -100),
    ],
)
async def test_follow_passband_has_dense_bins_and_correct_tone_position(
    virtual_clock, monkeypatch, width, sideband, carrier, tone, offset
):
    monkeypatch.setattr(fft_scope, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    tuned = 14_100_000
    if width == 2700:
        low, high = (0, width) if sideband == "upper" else (-width, 0)
    else:
        low, high = -width / 2, width / 2
    tap = Tap()
    usable = None if width == 2700 else (600 - width / 2, 600 + width / 2)
    margin = width / 8 if usable else 0
    if usable:
        low, high = -width / 2 - margin, width / 2 + margin
    source = AudioFftSource(
        tap, lambda: AudioPassband(tuned, low, high, sideband, carrier, usable)
    )
    frames = []
    source.on_frame(frames.append)
    rate = 48000
    samples = np.arange(int(rate * 0.3))
    pcm = np.rint(12000 * np.sin(2 * np.pi * tone * samples / rate)).astype("<i2")
    await source.start()
    try:
        for start in range(0, len(pcm), rate // 20):
            tap.callback(pcm[start : start + rate // 20].tobytes())
            await virtual_clock.elapse(0.05)
    finally:
        await source.stop()

    assert frames, "a frame must be available within the 0.3 second window"
    frame = frames[-1]
    assert len(frame.pixels) >= 200
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    actual = frame.coverage.start_hz + peak * (
        frame.coverage.end_hz - frame.coverage.start_hz
    ) / (len(frame.pixels) - 1)
    # Unknown-edge modes keep the legacy 11.72 Hz bins, so their peak can
    # only be placed within one bin; the zoom grid places it within 5 Hz.
    tolerance = 5 if usable else rate / 4096
    assert abs(actual - (tuned + offset)) <= tolerance


@pytest.mark.parametrize("sideband", ["upper", "lower"])
async def test_unknown_edges_keep_whole_audio(sideband):
    sign = 1 if sideband == "upper" else -1
    low, high = sorted((0, sign * 24000))
    tap = Tap()
    source = AudioFftSource(tap, lambda: AudioPassband(14_100_000, low, high, sideband))
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        tap.callback(np.zeros(4096, dtype="<i2").tobytes())
        assert source._zoom is None
        assert frames[-1].coverage == Coverage(14_100_000 + low, 14_100_000 + high)
    finally:
        await source.stop()


@pytest.mark.parametrize("change", ["retune", "width"])
async def test_zoom_fact_change_discards_history(change):
    facts = AudioPassband(14_100_000, -312.5, 312.5, "upper", -600, (350, 850))
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        tone = (12000 * np.sin(2 * np.pi * 600 * np.arange(14400) / 48000)).astype(
            "<i2"
        )
        tap.callback(tone.tobytes())
        assert frames
        frames.clear()
        facts = (
            AudioPassband(7_100_000, -312.5, 312.5, "upper", -600, (350, 850))
            if change == "retune"
            else AudioPassband(14_100_000, -62.5, 62.5, "upper", -600, (550, 650))
        )
        silence = np.zeros(14400, dtype="<i2")
        tap.callback(silence.tobytes())
        assert frames and not any(frames[-1].pixels)
    finally:
        await source.stop()


async def test_narrow_cw_tone_contrast(virtual_clock, monkeypatch):
    monkeypatch.setattr(fft_scope, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    sample_rate = 48000
    fft_size = 4096
    hop = sample_rate // 20
    tuned = 14_100_000
    facts = AudioPassband(tuned, -312.5, 312.5, "upper", -600)
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    frames = []
    source.on_frame(frames.append)

    default_scope = fft_scope.AudioFftScope(
        fft_size=fft_size, sample_rate=sample_rate, hop_size=hop
    )
    default_scope.set_center_freq(tuned)
    default_frames = []
    default_scope.on_frame(default_frames.append)

    count = fft_size + 39 * hop
    rng = np.random.default_rng(5910)
    spectrum = np.fft.rfft(rng.standard_normal(count))
    frequencies = np.fft.rfftfreq(count, 1 / sample_rate)
    spectrum[(frequencies < 350) | (frequencies > 850)] *= 10 ** (-45 / 20)
    noise = np.fft.irfft(spectrum, n=count)
    noise *= 400 / np.std(noise)
    tone_peak = 400 * np.sqrt(2) * 10 ** (15 / 20)
    tone = tone_peak * np.sin(2 * np.pi * 600 * np.arange(count) / sample_rate)
    pcm = np.rint(noise + tone).astype("<i2")

    await source.start()
    try:
        tap.callback(pcm[:fft_size].tobytes())
        default_scope.feed_audio(pcm[:fft_size].tobytes())
        for start in range(fft_size, count, hop):
            await virtual_clock.elapse(0.06)
            chunk = pcm[start : start + hop].tobytes()
            tap.callback(chunk)
            default_scope.feed_audio(chunk)
    finally:
        await source.stop()
        default_scope.stop()

    assert len(frames) == len(default_frames) == 40
    step = sample_rate / fft_size
    lo = int(np.ceil(287.5 / step))
    hi = int(np.floor(912.5 / step)) + 1
    tone_bin = round(600 / step) - lo
    tail = 12
    pixels = np.array([list(frame.pixels) for frame in frames[-tail:]])
    default_pixels = np.array(
        [
            list(frame.pixels[fft_size // 2 + lo : fft_size // 2 + hi])
            for frame in default_frames[-tail:]
        ]
    )
    noise_bins = np.arange(hi - lo) != tone_bin
    noise_px = np.median(pixels[:, noise_bins], axis=1)
    default_noise_px = np.median(default_pixels[:, noise_bins], axis=1)
    contrast = np.median(pixels[:, tone_bin] - noise_px)
    default_contrast = np.median(default_pixels[:, tone_bin] - default_noise_px)
    levels = (
        f"CW contrast {contrast:g} px (default {default_contrast:g} px), "
        f"noise {np.median(noise_px):g} px (default {np.median(default_noise_px):g} px)"
    )
    print(levels)
    assert contrast >= 75, levels
    assert contrast - default_contrast >= 25, levels
    assert np.median(default_noise_px) - np.median(noise_px) >= 45, levels


@pytest.mark.parametrize(
    "sideband,low,high,carrier,expected",
    [
        ("upper", 0, 24000, 0, (4, 298)),
        ("upper", -312.5, 312.5, -600, (25, 77)),
        ("lower", -312.5, 312.5, 600, (25, 77)),
        ("both", -600, 300, 0, (5, 51)),
        ("both", -900, -300, 0, (26, 76)),
        ("upper", 585, 610, 0, (4, 298)),
        ("upper", 585, 622, 0, (50, 53)),
        ("upper", 4000, 5000, 0, (4, 298)),
        # MOR-5911: a narrow shifted CW window (audio 28.75..91.25 Hz) has
        # bins 3..7; the 50 Hz clip alone left 5..7, three bins. Its own
        # bins are used, DC never; a range too narrow on its own still
        # falls back to the wide estimate.
        ("upper", -31.25, 31.25, -60, (3, 7)),
        ("upper", 0, 60, 0, (1, 5)),
        ("upper", 40, 70, 0, (4, 298)),
    ],
)
async def test_mapper_range_tracks_passband(sideband, low, high, carrier, expected):
    tuned = 14_100_000
    facts = AudioPassband(tuned, 0, 1000, "upper")
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    pcm = np.zeros(4096, dtype="<i2").tobytes()
    await source.start()
    try:
        tap.callback(pcm)
        facts = AudioPassband(tuned, low, high, sideband, carrier)
        tap.callback(pcm)
        assert source.producer._mapper._inband_bins == expected
        await source.stop()
        await source.start()
        tap.callback(pcm)
        assert source.producer._mapper._inband_bins == expected
    finally:
        await source.stop()


@pytest.mark.parametrize(
    "bounds,expected",
    [
        # MOR-5911 at 48 kHz / 4096 (11.72 Hz bins): the 50 Hz clip leaves
        # three bins of a range that has five, then one of a range with five.
        ((28.75, 91.25), (3, 7)),
        ((0, 60), (1, 5)),
        # Controls: a clipped range with enough bins is unchanged.
        ((585, 622), (50, 53)),
        ((100, 1000), (9, 85)),
        # The range is too narrow on its own: the wide estimate, as before.
        ((585, 610), (4, 298)),
        ((40, 70), (4, 298)),
        # The full default range keeps its legacy rounding, and the upper
        # edge stays capped at the voice band.
        ((0, 24000), (4, 298)),
        ((4000, 5000), (4, 298)),
    ],
)
def test_inband_bins_count_the_range_when_only_the_low_clip_shrinks_it(
    bounds, expected
):
    scope = fft_scope.AudioFftScope(fft_size=4096, sample_rate=48000)
    scope.set_inband_range_hz(bounds)
    assert scope._inband_bins() == expected
    assert scope._mapper._inband_bins == expected


@pytest.mark.parametrize(
    "sideband,lo,hi,carrier,expected",
    [
        ("upper", 300, 2700, 0, 14_101_500),
        ("lower", -2700, -300, 0, 14_098_500),
        ("upper", -300, 300, -700, 14_100_000),
    ],
)
async def test_real_pcm_passband_mapping(sideband, lo, hi, carrier, expected):
    facts = AudioPassband(14_100_000, lo, hi, sideband, carrier)
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts, fft_size=4096, sample_rate=48000)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    tone = 700 if carrier else 1500
    samples = np.sin(2 * np.pi * tone * np.arange(4096) / 48000)
    tap.callback((samples * 16000).astype("<i2").tobytes())
    frame = frames[-1]
    assert frame.receiver is None
    assert frame.db_floor < 0
    assert frame.db_per_pixel is not None and frame.db_per_pixel > 0
    assert lo <= frame.coverage.start_hz - facts.tuned_hz <= lo + 12
    assert hi - 12 <= frame.coverage.end_hz - facts.tuned_hz <= hi
    peak = int(np.argmax(np.frombuffer(frame.pixels, dtype=np.uint8)))
    peak_hz = frame.coverage.start_hz + peak * (
        frame.coverage.end_hz - frame.coverage.start_hz
    ) / (len(frame.pixels) - 1)
    assert abs(peak_hz - expected) < 25
    assert source.coverage_for(View(1, 2)) == Coverage(14_100_000 + lo, 14_100_000 + hi)
    await source.stop()
    assert tap.releases == 1


async def test_follow_live_and_release_on_cleanup_failure(monkeypatch):
    facts = AudioPassband(7_100_000, 0, 2400, "upper")
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    # MOR-4604: the follow window centres on the passband, not the dial.
    assert (await source.set_view(FollowView("vfo", 10000))).view == View(
        7_096_200, 7_106_200
    )
    await source.start()

    def fail(callback):
        raise RuntimeError("cleanup")

    monkeypatch.setattr(source.producer, "on_frame", fail)
    with pytest.raises(RuntimeError, match="cleanup"):
        await source.stop()
    assert tap.releases == 1


@pytest.mark.parametrize(
    "facts,span,expected",
    [
        # MOR-5900: a one-sided passband wider than the span keeps the span
        # on its audio-zero end, where the voice audio is: the start of an
        # upper sideband, the end of a lower one.
        (
            AudioPassband(14_100_000, 0, 24000, "upper"),
            5000,
            View(14_100_000, 14_105_000),
        ),
        (
            AudioPassband(14_100_000, 0, 24000, "upper"),
            10000,
            View(14_100_000, 14_110_000),
        ),
        (
            AudioPassband(14_100_000, -24000, 0, "lower"),
            5000,
            View(14_095_000, 14_100_000),
        ),
        (
            AudioPassband(14_100_000, -24000, 0, "lower"),
            10000,
            View(14_090_000, 14_100_000),
        ),
        # RTTY: the dial is the mark tone, so audio zero is 2125 Hz below it.
        (
            AudioPassband(14_100_000, -2125, 21875, "upper", -2125),
            5000,
            View(14_097_875, 14_102_875),
        ),
        # A passband that fits the span stays centred.
        (
            AudioPassband(14_100_000, 0, 24000, "upper"),
            24000,
            View(14_100_000, 14_124_000),
        ),
        (
            AudioPassband(14_100_000, 0, 2400, "upper"),
            5000,
            View(14_098_700, 14_103_700),
        ),
        # Narrow CW (pitch 600 Hz, 500 Hz filter): the browser asks for the
        # passband's own width, which stays centred on the pitch.
        (
            AudioPassband(14_100_000, -312.5, 312.5, "upper", -600),
            625,
            View(14_099_687.5, 14_100_312.5),
        ),
        (
            AudioPassband(14_100_000, -312.5, 312.5, "lower", 600),
            625,
            View(14_099_687.5, 14_100_312.5),
        ),
        # Two-sided audio keeps its centre, the dial.
        (
            AudioPassband(14_100_000, -24000, 24000, "both"),
            5000,
            View(14_097_500, 14_102_500),
        ),
    ],
)
def test_follow_view_keeps_the_audio_zero_end_of_a_wider_one_sided_passband(
    facts, span, expected
):
    source = AudioFftSource(Tap(), lambda: facts)
    assert source.resolve_view(FollowView("vfo", span)) == expected
    # The grant keeps reporting the whole native passband.
    assert source.coverage_for(FollowView("vfo", span)) == Coverage(
        facts.tuned_hz + facts.low_offset_hz, facts.tuned_hz + facts.high_offset_hz
    )


def test_follow_view_without_coverage_and_pinned_views_are_unchanged():
    """MOR-5900 moves only a follow span narrower than a one-sided passband."""
    facts = AudioPassband(14_100_000, 0, 24000, "upper")
    source = AudioFftSource(Tap(), lambda: facts)
    assert source.resolve_view(View(14_113_000, 14_118_000)) == View(
        14_113_000, 14_118_000
    )
    assert source.coverage_for(View(14_113_000, 14_118_000)) == Coverage(
        14_100_000, 14_124_000
    )
    # A passband outside the PCM range has no coverage: the view stays on
    # the dial.
    outside = AudioFftSource(
        Tap(), lambda: AudioPassband(14_100_000, 30000, 31000, "upper")
    )
    assert outside.coverage_for(FollowView("vfo", 5000)) is None
    assert outside.resolve_view(FollowView("vfo", 5000)) == View(14_097_500, 14_102_500)


@pytest.mark.parametrize(
    "facts,span,tone,expected",
    [
        # MOR-5900: a 5..10 kHz follow crop of a 24 kHz sideband keeps the
        # 1 kHz tone, on both sidebands.
        (
            AudioPassband(14_100_000, 0, 24000, "upper"),
            5000,
            1000,
            View(14_100_000, 14_105_000),
        ),
        (
            AudioPassband(14_100_000, 0, 24000, "upper"),
            10000,
            1000,
            View(14_100_000, 14_110_000),
        ),
        (
            AudioPassband(14_100_000, -24000, 0, "lower"),
            5000,
            1000,
            View(14_095_000, 14_100_000),
        ),
        (
            AudioPassband(14_100_000, -24000, 0, "lower"),
            10000,
            1000,
            View(14_090_000, 14_100_000),
        ),
        # Narrow CW (pitch 600 Hz, 500 Hz filter) is unchanged: the span is
        # the passband, and the station on the pitch sits in its middle.
        (
            AudioPassband(14_100_000, -312.5, 312.5, "upper", -600),
            625,
            600,
            View(14_099_687.5, 14_100_312.5),
        ),
    ],
)
async def test_narrow_follow_view_keeps_the_tone_through_the_hub(
    facts, span, tone, expected
):
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    grant = await source.set_view(FollowView("vfo", span))
    assert grant.view == expected
    # The grant reports the whole native passband, not the crop.
    assert grant.coverage == Coverage(
        facts.tuned_hz + facts.low_offset_hz, facts.tuned_hz + facts.high_offset_hz
    )
    encoded = []
    hub = ScopeHub(encoder=lambda frame: encoded.append(frame) or b"frame")
    hub.register("audio", source)
    sub = await hub.subscribe(
        Subscription("audio", None, FollowView("vfo", span), 1024, 20)
    )
    try:
        samples = np.sin(2 * np.pi * tone * np.arange(4096) / 48000)
        tap.callback((samples * 16000).astype("<i2").tobytes())
        assert await sub.receive() == b"frame"
        frame = encoded[-1]
        assert sub.granted.view == expected
        assert (frame.view_start_hz, frame.view_end_hz) == (
            expected.start_hz,
            expected.end_hz,
        )
        columns = np.frombuffer(frame.pixels, dtype=np.uint8)
        assert len(columns) == frame.width == sub.granted.width
        # A column's audio is its RF offset from the frame's audio zero (the
        # carrier), mirrored on a lower sideband.
        column_hz = span / len(columns)
        rf = frame.view_start_hz + (np.arange(len(columns)) + 0.5) * column_hz
        audio = (1 if facts.sideband == "upper" else -1) * (
            rf - facts.tuned_hz - facts.carrier_offset_hz
        )
        at_tone = np.abs(audio - tone) <= 3 * 48000 / 4096
        # The frame's maximum is the tone, well above the rest of the crop.
        assert columns[at_tone].max() == columns.max() >= 100
        assert int(columns.max()) - int(np.median(columns)) >= 60
    finally:
        await sub.close()
    assert tap.releases == 1


async def test_pcm_frame_routes_through_real_hub_and_releases_on_last_close():
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import ScopeSourcePlugin, Subscription

    tap = Tap()
    source = AudioFftSource(tap, lambda: AudioPassband(14_100_000, 300, 2700, "upper"))
    plugin: ScopeSourcePlugin = source
    encoded = []

    def encode(frame):
        encoded.append(frame)
        return b"frame"

    hub = ScopeHub(encoder=encode)
    hub.register("audio", plugin)
    request = Subscription("audio", None, View(14_099_000, 14_104_000), 64, 20)
    first = await hub.subscribe(request)
    second = await hub.subscribe(request)
    samples = np.sin(2 * np.pi * 1500 * np.arange(4096) / 48000)
    tap.callback((samples * 16000).astype("<i2").tobytes())
    assert await first.receive() == await second.receive() == b"frame"
    assert len(encoded) == 1
    assert encoded[0].receiver is None
    assert encoded[0].coverage_start_hz > request.view.start_hz
    assert encoded[0].coverage_end_hz < request.view.end_hz
    await first.close()
    assert tap.releases == 0
    await second.close()
    assert tap.releases == 1


async def test_constructor_does_not_require_observed_passband():
    def facts():
        raise ValueError("passband not observed")

    source = AudioFftSource(Tap(), facts)
    with pytest.raises(ValueError, match="passband not observed"):
        source.coverage_for(View(7_100_000, 7_103_000))


@pytest.mark.parametrize("old_count", [3072, 4096])
async def test_geometry_change_discards_pcm_and_fft_history(
    old_count, virtual_clock, monkeypatch
):
    import rigplane.audio.fft_scope as fft_module

    from types import SimpleNamespace

    monkeypatch.setattr(fft_module, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    facts = AudioPassband(14_100_000, 300, 2700, "upper")
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    tone = (np.sin(2 * np.pi * 1500 * np.arange(old_count) / 48000) * 16000).astype(
        "<i2"
    )
    tap.callback(tone.tobytes())
    frames.clear()
    facts = AudioPassband(7_100_000, -2700, -300, "lower")
    noise = np.random.default_rng(12).integers(-100, 101, 4096, dtype=np.int16)
    await virtual_clock.elapse(0.1)
    tap.callback(noise[:1024].tobytes())
    assert not frames
    tap.callback(noise[1024:].tobytes())
    assert len(frames) == 1
    reference_tap = Tap()
    reference = AudioFftSource(reference_tap, lambda: facts)
    expected = []
    reference.on_frame(expected.append)
    await reference.start()
    reference_tap.callback(noise.tobytes())
    assert frames[0] == expected[0]
    await source.stop()
    await reference.stop()


def test_symmetric_passband_covers_tuned_plus_minus_half():
    from rigplane.audio.scope_source import AudioPassband as Passband

    facts = Passband(14_100_000, -1800, 1800, "both")
    source = AudioFftSource(Tap(), lambda: facts)
    assert source.coverage_for(View(14_000_000, 14_200_000)) == Coverage(
        14_098_200, 14_101_800
    )


async def test_symmetric_passband_emits_main_crop_slice():
    from rigplane.audio.scope_source import AudioPassband as Passband

    facts = Passband(14_100_000, -1800, 1800, "both")
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts, fft_size=4096, sample_rate=48000)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        tone = (np.sin(2 * np.pi * 1500 * np.arange(4096) / 48000) * 16000).astype(
            "<i2"
        )
        tap.callback(tone.tobytes())
        frame = frames[-1]
        assert frame.coverage == Coverage(14_098_200, 14_101_800)
        assert len(frame.pixels) == 307
    finally:
        await source.stop()


async def test_full_spectrum_slice_matches_main_producer_pixels(
    virtual_clock, monkeypatch
):
    import rigplane.audio.fft_scope as fft_module
    from types import SimpleNamespace

    from rigplane.audio.fft_scope import AudioFftScope

    monkeypatch.setattr(fft_module, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    tuned = 14_100_000
    main = AudioFftScope(fft_size=2048, sample_rate=48000)
    main.set_center_freq(tuned)
    main_frames = []
    main.on_frame(main_frames.append)
    facts = AudioPassband(tuned, -24000, 24000, "both")
    tap = Tap()
    new = AudioFftSource(tap, lambda: facts, fft_size=2048, sample_rate=48000)
    new_frames = []
    new.on_frame(new_frames.append)
    await new.start()
    try:
        pcm = (np.sin(2 * np.pi * 1500 * np.arange(2048 * 6) / 48000) * 16000).astype(
            "<i2"
        )
        for window in range(6):
            chunk = pcm[window * 2048 : (window + 1) * 2048].tobytes()
            main.feed_audio(chunk)
            tap.callback(chunk)
            await virtual_clock.elapse(0.06)
        assert main_frames and new_frames
        assert (main_frames[-1].start_freq_hz, main_frames[-1].end_freq_hz) == (
            tuned - 24000,
            tuned + 24000,
        )
        assert new_frames[-1].pixels == main_frames[-1].pixels
        assert new_frames[-1].db_floor == main_frames[-1].db_floor < 0
        assert new_frames[-1].db_per_pixel == main_frames[-1].db_per_pixel
        assert new_frames[-1].coverage == Coverage(tuned - 24000, tuned + 24000)
    finally:
        await new.stop()


async def test_ruled_slice_places_tone_at_main_offset(virtual_clock, monkeypatch):
    import rigplane.audio.fft_scope as fft_module
    from types import SimpleNamespace

    from rigplane.audio.fft_scope import AudioFftScope

    monkeypatch.setattr(fft_module, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    tuned = 14_100_000
    main = AudioFftScope(fft_size=4096, sample_rate=48000)
    main.set_center_freq(tuned)
    main.set_mode_bandwidth(3600)
    main_frames = []
    main.on_frame(main_frames.append)
    facts = AudioPassband(tuned, -1800, 1800, "both")
    tap = Tap()
    new = AudioFftSource(tap, lambda: facts, fft_size=4096, sample_rate=48000)
    new_frames = []
    new.on_frame(new_frames.append)
    await new.start()
    try:
        pcm = (np.sin(2 * np.pi * 1500 * np.arange(4096 * 6) / 48000) * 16000).astype(
            "<i2"
        )
        for window in range(6):
            chunk = pcm[window * 4096 : (window + 1) * 4096].tobytes()
            main.feed_audio(chunk)
            tap.callback(chunk)
            await virtual_clock.elapse(0.06)
        assert main_frames and new_frames
        assert (main_frames[-1].start_freq_hz, main_frames[-1].end_freq_hz) == (
            tuned - 1792,
            tuned + 1792,
        )
        assert new_frames[-1].coverage == Coverage(tuned - 1800, tuned + 1800)
        assert len(new_frames[-1].pixels) == len(main_frames[-1].pixels) == 307
        new_peak = int(np.argmax(np.frombuffer(new_frames[-1].pixels, dtype=np.uint8)))
        main_peak = int(
            np.argmax(np.frombuffer(main_frames[-1].pixels, dtype=np.uint8))
        )
        assert abs(new_peak - main_peak) <= 1
    finally:
        await new.stop()


@pytest.mark.parametrize("old_count", [3072, 4096])
async def test_unavailable_facts_drop_pcm_and_recovery_cannot_mix_history(
    old_count, virtual_clock, monkeypatch, caplog
):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import logging
    import rigplane.audio.fft_scope as fft_module

    caplog.set_level(logging.WARNING)

    monkeypatch.setattr(fft_module, "time", SimpleNamespace(monotonic=virtual_clock))
    valid = AudioPassband(14_100_000, 300, 2700, "upper")
    available = True

    def facts():
        if not available:
            raise ValueError("RF mapping unavailable")
        return valid

    tap = Tap()
    source = AudioFftSource(tap, facts)
    frames = []
    source.on_frame(frames.append)
    await source.start()
    try:
        old = (np.sin(2 * np.pi * 1500 * np.arange(old_count) / 48000) * 16000).astype(
            "<i2"
        )
        tap.callback(old.tobytes())
        frames.clear()
        stop = Mock(wraps=source.producer.stop)
        monkeypatch.setattr(source.producer, "stop", stop)
        available = False
        for _ in range(3):
            tap.callback(bytes(1920))
        assert stop.call_count == 1
        assert not frames and source._frame_facts is None
        assert not caplog.records
        available = True
        noise = np.random.default_rng(31).integers(-100, 101, 4096, dtype=np.int16)
        await virtual_clock.elapse(0.1)
        tap.callback(noise[:1024].tobytes())
        assert not frames
        tap.callback(noise[1024:].tobytes())
        reference_tap = Tap()
        reference = AudioFftSource(reference_tap, lambda: valid)
        expected = []
        reference.on_frame(expected.append)
        await reference.start()
        try:
            reference_tap.callback(noise.tobytes())
            assert frames == expected and len(frames) == 1
        finally:
            await reference.stop()
    finally:
        await source.stop()


@pytest.mark.parametrize(
    "sideband,lo,hi,width",
    [
        ("upper", 0, 2400, 103),
        ("lower", -2400, 0, 103),
        ("both", -1200, 1200, 103),
        ("both", -1800, 1800, 153),
    ],
)
async def test_real_pcm_hub_grants_only_emitted_crop_bins(sideband, lo, hi, width):
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    facts = AudioPassband(14_100_000, lo, hi, sideband)
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts, fft_size=2048, sample_rate=48000)
    native, encoded = [], []
    source.on_frame(native.append)
    hub = ScopeHub(encoder=lambda frame: encoded.append(frame) or b"frame")
    hub.register("audio", source)
    view = View(facts.tuned_hz + lo, facts.tuned_hz + hi)
    sub = await hub.subscribe(Subscription("audio", None, view, 1024, 20))
    try:
        pcm = (
            (16000 * np.sin(2 * np.pi * 700 * np.arange(2048) / 48000))
            .astype("<i2")
            .tobytes()
        )
        tap.callback(pcm)
        assert len(native[-1].pixels) == width
        await asyncio.sleep(0)
        assert encoded[-1].width == sub.granted.width == width
        assert len(encoded[-1].pixels) == width
        assert native[-1].native_width == source.capabilities().native_width == width
    finally:
        await sub.close()


async def test_real_pcm_crop_width_changes_update_existing_hub_client(
    virtual_clock, monkeypatch
):
    import rigplane.audio.fft_scope as fft_module
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    from types import SimpleNamespace

    monkeypatch.setattr(fft_module, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    facts = AudioPassband(14_100_000, 0, 2400, "upper")
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts, fft_size=2048, sample_rate=48000)
    encoded = []
    hub = ScopeHub(encoder=lambda frame: encoded.append(frame) or b"frame")
    hub.register("audio", source)
    sub = await hub.subscribe(
        Subscription("audio", None, View(14_097_600, 14_102_400), 2800, 20)
    )
    try:
        pcm = (
            (16000 * np.sin(2 * np.pi * 700 * np.arange(2048) / 48000))
            .astype("<i2")
            .tobytes()
        )
        for lo, hi, sideband, width in [
            (0, 2400, "upper", 103),
            (-1200, 0, "lower", 52),
            (-1800, 1800, "both", 153),
        ]:
            facts = AudioPassband(14_100_000, lo, hi, sideband)
            await virtual_clock.elapse(0.1)
            tap.callback(pcm)
            await asyncio.sleep(0)
            assert encoded[-1].width == sub.granted.width == width
            assert source.capabilities().native_width == width
            assert encoded[-1].pixels is not None and max(encoded[-1].pixels) >= 100
    finally:
        await sub.close()


@pytest.mark.parametrize("model", ["ic7300", "ftx1"])
@pytest.mark.parametrize(
    "mode", ["AM", "FM", "WFM", "AM-N", "FM-N", "DATA-FM", "DATA-FM-N"]
)
async def test_symmetric_web_mode_real_pcm_reaches_both_rf_halves(model, mode):
    from rigplane.web.server import WebServer, WebConfig
    from rigplane.web.scope_sources import WebScopePcmTap
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription
    from test_audio_scope_dispatch import _seed_audio_facts

    server = WebServer(None, WebConfig(radio_model=model))
    _seed_audio_facts(server, mode=mode, frequency=14_100_000, width=2400)
    # The production tap carries the PCM route's sample rate (MOR-5865).
    facts = WebScopePcmTap(server, sample_rate=48000).facts
    tap = Tap()
    source = AudioFftSource(tap, facts, fft_size=2048, sample_rate=48000)
    encoded = []
    hub = ScopeHub(encoder=lambda frame: encoded.append(frame) or b"frame")
    hub.register("audio", source)
    sub = await hub.subscribe(
        Subscription("audio", None, View(14_098_800, 14_101_200), 1024, 20)
    )
    try:
        pcm = (
            (16000 * np.sin(2 * np.pi * 700 * np.arange(2048) / 48000))
            .astype("<i2")
            .tobytes()
        )
        tap.callback(pcm)
        await asyncio.sleep(0)
        frame = encoded[-1]
        assert facts().sideband == "both"
        assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
            14_098_800,
            14_101_200,
        )
        assert max(frame.pixels[: len(frame.pixels) // 2]) >= 100
        assert max(frame.pixels[len(frame.pixels) // 2 :]) >= 100
    finally:
        await sub.close()


async def test_real_audio_producer_tracks_only_positive_hub_demand():
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    tap = Tap()
    source = AudioFftSource(tap, lambda: AudioPassband(14_100_000, 0, 2400, "upper"))
    hub = ScopeHub(encoder=lambda frame: b"frame")
    hub.register("audio", source)
    request = Subscription("audio", None, View(14_100_000, 14_102_400), 1024, 0)
    paused = await hub.subscribe(request)
    assert tap.callback is None and tap.releases == 0
    active = await hub.subscribe(Subscription("audio", None, request.view, 1024, 20))
    assert tap.callback is not None
    await active.close()
    assert tap.callback is None and tap.releases == 1 and not paused._closed
    resumed = await hub.subscribe(Subscription("audio", None, request.view, 1024, 20))
    assert tap.callback is not None
    await paused.close()
    assert tap.releases == 1
    await resumed.close()
    assert tap.callback is None and tap.releases == 2


async def test_symmetric_mode_wider_than_pcm_nyquist_reports_only_available_rf():
    from rigplane.scope.hub import ScopeHub
    from rigplane.scope.models import Subscription

    facts = AudioPassband(14_100_000, -48000, 48000, "both")
    tap = Tap()
    source = AudioFftSource(tap, lambda: facts, fft_size=2048, sample_rate=48000)
    view = View(14_076_000, 14_124_000)
    assert source.coverage_for(view) == Coverage(view.start_hz, view.end_hz)
    encoded = []
    hub = ScopeHub(encoder=lambda frame: encoded.append(frame) or b"frame")
    hub.register("audio", source)
    sub = await hub.subscribe(Subscription("audio", None, view, 4096, 20))
    try:
        pcm = (
            (16000 * np.sin(2 * np.pi * 1000 * np.arange(2048) / 48000))
            .astype("<i2")
            .tobytes()
        )
        tap.callback(pcm)
        await asyncio.sleep(0)
        frame = encoded[-1]
        assert frame.width == 2049
        assert (frame.coverage_start_hz, frame.coverage_end_hz) == (
            view.start_hz,
            view.end_hz,
        )
        for pixels, start in (
            (frame.pixels[:1024], view.start_hz),
            (frame.pixels[1024:], facts.tuned_hz),
        ):
            peak = int(np.argmax(np.frombuffer(pixels, dtype=np.uint8)))
            peak_hz = start + peak * 48000 / 2048
            assert abs(abs(peak_hz - facts.tuned_hz) - 1000) < 50
    finally:
        await sub.close()


async def test_long_fft_window_keeps_twenty_frames_a_second(monkeypatch):
    """MOR-4604: the 4096-point production window overlaps to keep 20 fps."""
    from types import SimpleNamespace

    from rigplane.audio import fft_scope
    from rigplane.testing.timing import ManualClock

    clock = ManualClock(1)
    monkeypatch.setattr(fft_scope, "time", SimpleNamespace(monotonic=clock))
    tap = Tap()
    source = AudioFftSource(
        tap,
        lambda: AudioPassband(14_100_000, 0, 2400, "upper"),
        fft_size=4096,
        sample_rate=48000,
    )
    frames = []
    source.on_frame(frames.append)
    await source.start()
    rng = np.random.default_rng(4604)
    pcm = (rng.uniform(-1, 1, 48000 + 4096) * 3000).astype("<i2").tobytes()
    for start in range(0, len(pcm), 4800):  # one 50 ms frame interval per delivery
        tap.callback(pcm[start : start + 4800])
        clock.advance(0.05)
    await source.stop()
    assert len(frames) >= 20
