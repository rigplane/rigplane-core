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


@pytest.mark.parametrize(("width", "expected"), [(50, 13), (100, 27), (500, 133)])
def test_cw_bins_peak_and_first_window(width: int, expected: int) -> None:
    frames = analyser(width).feed(tone(610.3))
    assert frames
    frame = frames[0]
    assert abs(frame.true_bin_count - expected) <= 1
    assert abs(frame.frequencies_hz[np.argmax(frame.db)] - 610.3) < 2
    if width == 50:
        assert frame.first_valid_time_s <= 0.290
    assert frame.time_s == frame.first_valid_time_s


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
