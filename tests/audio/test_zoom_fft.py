"""Streaming zoom FFT contract, exercised with deterministic PCM16."""

import numpy as np
import pytest

from rigplane.audio.zoom_fft import AudioZoomFft

RATE = 48_000


def analyser(width: int) -> AudioZoomFft:
    return AudioZoomFft(
        RATE, 600 - width * 0.625, 600 + width * 0.625, 600 - width / 2, 600 + width / 2
    )


def tone(frequency: float, seconds: float = 0.7) -> np.ndarray:
    t = np.arange(round(seconds * RATE)) / RATE
    rng = np.random.default_rng(5985)
    samples = 20000 * np.cos(2 * np.pi * frequency * t) + rng.uniform(-0.1, 0.1, t.size)
    return np.clip(np.round(samples), -32768, 32767).astype(np.int16)


@pytest.mark.parametrize(("width", "expected"), [(50, 5), (100, 9), (500, 43)])
def test_cw_bins_peak_and_first_window(width: int, expected: int) -> None:
    frames = analyser(width).feed(tone(610.3))
    assert frames
    frame = frames[0]
    # True bins = usable width / (decimated rate / window_samples) + 1 at 85 ms: 50/11.72+1 = 5, 100/11.72+1 = 9, 500/11.78+1 = 43.
    assert frame.true_bin_count == expected
    assert abs(frame.frequencies_hz[np.argmax(frame.db)] - 610.3) < 2
    if width == 50:
        assert frame.first_valid_time_s <= 0.290
    assert frame.time_s == frame.first_valid_time_s


@pytest.mark.parametrize(("width", "expected"), [(50, 16), (100, 32), (500, 163)])
def test_zoom_window_samples_at_85_ms(width: int, expected: int) -> None:
    # window = round(decimated rate * 0.085): 187.5*0.085 = 16, 375*0.085 = 32, 1920*0.085 = 163.
    assert analyser(width).window_samples == expected


def test_60ms_burst_reaches_continuous_level_at_30_fps() -> None:
    def at_tone(frames: list) -> float:
        # Display peak at the tone: max over the padded grid within +-6 Hz (half the 11.72 Hz true bin at decimation 128, window 32).
        return max(
            float(np.max(frame.db[np.abs(frame.frequencies_hz - 600) <= 6]))
            for frame in frames
        )

    continuous = AudioZoomFft(RATE, 537.5, 662.5, 550, 650, fps=30)
    steady = at_tone(continuous.feed(tone(600, seconds=1.0)))
    burst_analyser = AudioZoomFft(RATE, 537.5, 662.5, 550, 650, fps=30)
    signal = np.zeros(2 * RATE, dtype=np.int16)
    burst_start, burst_end = 1.0, 1.0 + round(0.060 * RATE) / RATE
    signal[RATE : RATE + round(0.060 * RATE)] = tone(600, seconds=0.2)[
        : round(0.060 * RATE)
    ]
    frames = []
    for start in range(0, signal.size, 480):  # 10 ms chunks
        frames.extend(burst_analyser.feed(signal[start : start + 480]))
    # Window is 32 decimated samples * 128 / 48000 = 85.3 ms ending at time_s; keep only windows overlapping the burst.
    window_s = burst_analyser.window_samples * burst_analyser.decimation / RATE
    burst_frames = [
        frame
        for frame in frames
        if frame.time_s > burst_start and frame.time_s - window_s < burst_end
    ]
    assert burst_frames
    # A 34-phase sweep (1 ms steps over the 1600-sample hop at 30 fps),
    # using a 60 ms dit, 85 ms window, 612 Hz tone and the padded-grid peak
    # within +-6 Hz, measured worst/median losses of 1.98/0.78 dB (CW 500),
    # 1.80/0.74 dB (CW 100), and 1.67/0.57 dB (CW 50). A dit between frame
    # centres can lose up to 2 dB; round the worst measured loss up to 2.0 dB.
    assert at_tone(burst_frames) >= steady - 2.0


def test_alias_rejection() -> None:
    desired = analyser(100).feed(tone(610))[1]
    alias = analyser(100).feed(tone(610 + RATE / analyser(100).decimation))[1]
    assert np.max(desired.db) - np.max(alias.db) >= 50


def test_chunk_independence_and_reset() -> None:
    pcm = tone(612.3)
    expected = analyser(50).feed(pcm)
    chunked = analyser(50)
    actual = []
    for chunk in np.array_split(pcm, 137):
        actual.extend(chunked.feed(chunk))
    assert len(actual) == len(expected)
    for left, right in zip(actual, expected, strict=True):
        assert left.time_s == right.time_s
        np.testing.assert_allclose(left.db, right.db, atol=1e-5)
    chunked.reset()
    after_reset = chunked.feed(pcm)
    assert len(after_reset) == len(expected)
    for left, right in zip(after_reset, expected, strict=True):
        np.testing.assert_allclose(left.db, right.db, atol=1e-5)


def test_silence_has_no_peak() -> None:
    frames = analyser(50).feed(np.zeros(RATE // 2, dtype=np.int16))
    assert frames
    assert all(np.isneginf(frame.db).all() for frame in frames)
