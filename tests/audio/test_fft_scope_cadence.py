"""Frame cadence is counted in audio samples, not wall-clock time (MOR-5985)."""

from types import SimpleNamespace

import numpy as np
import pytest

from rigplane.audio import fft_scope
from rigplane.audio.fft_scope import AudioFftScope
from rigplane.audio.zoom_fft import AudioZoomFft
from rigplane.testing.timing import ManualClock


@pytest.mark.parametrize("step_ms", [9.98, 10.00])
def test_every_hop_emits_even_when_audio_runs_ahead_of_the_host_clock(
    monkeypatch, step_ms
):
    clock = ManualClock(1)
    # Local to this module only; on the gated code this clock drove the
    # wall-clock gate, on the fixed code nothing reads it.
    monkeypatch.setattr(
        fft_scope, "time", SimpleNamespace(monotonic=clock), raising=False
    )
    scope = AudioFftScope(
        fft_size=4096, fps=30, avg_count=1, sample_rate=48000, hop_size=1600
    )
    scope.set_center_freq(14_100_000)
    frames = []
    scope.on_frame(frames.append)
    tone = (8000 * np.sin(2 * np.pi * 1000 * np.arange(480) / 48000)).astype("<i2")
    chunk = tone.tobytes()
    for _ in range(1000):  # 10 s of 48 kHz PCM in 10 ms (480-sample) chunks
        scope.feed_audio(chunk)
        clock.advance(step_ms / 1000)
    # 480000 samples: first frame at 4096, then one per 1600 -> (480000-4096)//1600 + 1 = 298
    assert len(frames) == 298


@pytest.mark.parametrize("step_ms", [9.98, 10.00])
def test_zoom_every_hop_emits_at_30_fps(step_ms):
    # step_ms documents the host-clock arrival spacing; the zoom cadence
    # counts input samples only, so both spacings give the same count.
    zoom = AudioZoomFft(48000, 537.5, 662.5, 550, 650, fps=30)
    frames = []
    tone = (8000 * np.sin(2 * np.pi * 600 * np.arange(480) / 48000)).astype("<i2")
    for _ in range(1000):  # 10 s in 10 ms chunks, as in the non-zoom test
        frames.extend(zoom.feed(tone))
    # Decimation 128, window 32, first end at output 36, then one frame per 12.5 outputs (= 1600 input samples at 30 fps) up to output 3743 -> 297 frames.
    assert len(frames) == 297
