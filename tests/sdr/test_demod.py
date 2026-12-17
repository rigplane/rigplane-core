"""Reusable synthetic receiver measurements and streaming contract checks."""

from __future__ import annotations

import json
import subprocess
import sys
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import numpy as np
import pytest

from rigplane.sdr.decimator import kaiser_lowpass
from rigplane.sdr.demod import AUDIO_RATE, MODES, Demodulator, StageSeconds
from rigplane.sdr.demod_core import DemodCore
from rigplane.sdr.demod_tool import DemodMetrics, StageTiming
from rigplane.sdr.types import IqBlock
from rigplane.testing.timing import VirtualClock


class Receiver(Protocol):
    def process(self, block: IqBlock) -> list[np.ndarray]: ...


Factory = Callable[[str, float, bool], Receiver]
RATE = 96_000


def run_signal(receiver: Receiver, signal: np.ndarray, rate: int = RATE) -> np.ndarray:
    frames = []
    for start in range(0, len(signal), rate // 50):
        samples = np.asarray(signal[start : start + rate // 50], dtype=np.complex64)
        samples.flags.writeable = False
        frames.extend(
            receiver.process(IqBlock(samples, 10_000_000, rate, start / rate))
        )
    return np.concatenate(frames) if frames else np.empty(0)


def tone_amplitude(audio: np.ndarray, hz: float) -> float:
    t = np.arange(len(audio)) / AUDIO_RATE
    return float(abs(2 * np.mean(audio * np.exp(-2j * np.pi * hz * t))))


def sinad(audio: np.ndarray, hz: float) -> float:
    t = np.arange(len(audio)) / AUDIO_RATE
    basis = np.column_stack(
        (np.sin(2 * np.pi * hz * t), np.cos(2 * np.pi * hz * t), np.ones(len(t)))
    )
    coefficients = np.linalg.lstsq(basis, audio, rcond=None)[0]
    fit = basis @ coefficients
    desired = basis[:, :2] @ coefficients[:2]
    power = float(np.mean(desired**2))
    if power <= 1e-24:
        return float("-inf")
    noise = audio - fit
    return float(10 * np.log10(power / max(np.mean(noise**2), 1e-30)))


@pytest.mark.parametrize("offset", [0.0, 0.25, -0.25])
def test_sinad_rejects_constant_audio(offset: float) -> None:
    quality = sinad(np.full(AUDIO_RATE, offset), 1000)
    assert quality == float("-inf")
    assert quality <= 10
    assert 100 * 10 ** (-quality / 20) >= 10


def test_sinad_ignores_dc_offset() -> None:
    t = np.arange(AUDIO_RATE) / AUDIO_RATE
    audio = 0.2 * np.sin(2 * np.pi * 1000 * t) + 0.02 * np.cos(2 * np.pi * 2300 * t)
    assert sinad(audio + 3, 1000) == pytest.approx(sinad(audio, 1000), abs=1e-8)


def measure_quality(factory: Factory) -> dict[str, float]:
    """Measure identical deterministic stimuli for any adapter matching Factory."""
    t = np.arange(RATE * 3) / RATE
    rng = np.random.default_rng(5509)
    carrier = np.exp(2j * np.pi * 1000 * t)
    two_tone = 0.2 * carrier + 0.2 * np.exp(-2j * np.pi * 1700 * t)
    ssb = run_signal(factory("USB", 3000, False), two_tone)[AUDIO_RATE:]
    rejection = 20 * np.log10(
        tone_amplitude(ssb, 1000) / max(tone_amplitude(ssb, 1700), 1e-15)
    )
    noise = (rng.standard_normal(len(t)) + 1j * rng.standard_normal(len(t))) * 0.00003
    weak = run_signal(factory("USB", 3000, True), 0.001 * carrier + noise)[AUDIO_RATE:]
    am_signal = (1 + 0.3 * np.cos(2 * np.pi * 1000 * t)).astype(np.complex64) * 0.5
    am = run_signal(factory("AM", 8000, False), am_signal)[AUDIO_RATE:]
    fm_signal = np.exp(1j * 3 * np.sin(2 * np.pi * 1000 * t))
    fm = run_signal(factory("NFM", 16000, False), fm_signal)[AUDIO_RATE:]
    step = np.where(t < 1, 0.002, 0.2) * carrier
    out = run_signal(factory("USB", 3000, True), step)
    rms = np.sqrt(np.mean(out[: len(out) // 960 * 960].reshape(-1, 960) ** 2, axis=1))
    final = float(np.mean(rms[-20:]))
    after = rms[50:]
    settled = next(
        (i for i in range(len(after)) if np.all(np.abs(after[i:] / final - 1) < 0.1)),
        len(after),
    )
    return {
        "sideband_rejection_db": float(rejection),
        "weak_sinad_db": sinad(weak, 1000),
        "am_distortion_percent": float(100 * 10 ** (-sinad(am, 1000) / 20)),
        "nfm_sinad_db": sinad(fm, 1000),
        "agc_settle_ms": float(settled * 20),
        "agc_overshoot_db": float(
            20 * np.log10(max(float(np.max(after)), 1e-12) / final)
        ),
    }


def factory(mode: str, bandwidth: float, agc: bool) -> Receiver:
    return Demodulator(RATE, 10_000_000, 0, mode, bandwidth, agc=agc)  # type: ignore[arg-type]


def test_b6_quality() -> None:
    values = measure_quality(factory)
    assert values["sideband_rejection_db"] > 30
    assert values["weak_sinad_db"] > 3
    assert values["am_distortion_percent"] < 10
    assert values["nfm_sinad_db"] > 10
    assert values["agc_settle_ms"] < 1000
    assert values["agc_overshoot_db"] < 6


def measure_latency(factory: Factory) -> dict[str, float]:
    """Measure virtual-clock scheduling latency, excluding actual CPU time."""
    delays = [_burst_latency(factory, offset) for offset in (0, 240, 480, 960, 1440)]
    return {
        "median_ms": float(np.median(delays) * 1000),
        "p95_ms": float(np.percentile(delays, 95) * 1000),
    }


def _burst_latency(factory: Factory, burst_sample: int) -> float:
    clock = VirtualClock(start=100.0)
    receiver = factory("USB", 3000, False)
    burst_block = 10
    detected = None
    for n in range(20):
        t = np.arange(RATE // 50) / RATE + n / 50
        active = (
            n * (RATE // 50) + np.arange(RATE // 50)
            >= burst_block * (RATE // 50) + burst_sample
        )
        samples = np.asarray(
            0.3 * active * np.exp(2j * np.pi * 1000 * t), dtype=np.complex64
        )
        block = IqBlock(samples, 10_000_000, RATE, clock())
        clock.advance(0.02)
        for frame in receiver.process(block):
            if n >= burst_block and np.max(np.abs(frame)) > 0.02 and detected is None:
                detected = clock() - (100.0 + burst_block * 0.02)
    assert detected is not None
    return detected


def test_b5_paced_block_latency() -> None:
    latency = measure_latency(factory)
    assert 0 < latency["median_ms"] <= latency["p95_ms"] < 80


@pytest.mark.parametrize("rate", [48_000, 96_000, 2_000_000])
def test_offset_and_block_boundaries(rate: int) -> None:
    t = np.arange(rate // 5) / rate
    signal = np.asarray(0.2 * np.exp(2j * np.pi * 6000 * t), dtype=np.complex64)
    receiver = Demodulator(rate, 10_000_000, 5000, "USB", 3000, agc=False)
    out = run_signal(receiver, signal, rate)
    assert len(out) >= 8 * 960
    assert tone_amplitude(out[4800:], 1000) > 0.1


def test_arbitrary_blocks_and_lsb() -> None:
    rate = 100_000
    t = np.arange(rate // 2) / rate
    signal = np.asarray(0.2 * np.exp(-2j * np.pi * 6000 * t), dtype=np.complex64)
    normal = Demodulator(rate, 10_000_000, -5000, "LSB", 3000, agc=False)
    reference = run_signal(normal, signal, rate)
    split = Demodulator(rate, 10_000_000, -5000, "LSB", 3000, agc=False)
    frames = []
    for start in range(0, len(signal), 777):
        frames.extend(
            split.process(
                IqBlock(signal[start : start + 777], 10_000_000, rate, start / rate)
            )
        )
    output = np.concatenate(frames)
    np.testing.assert_allclose(output, reference, atol=1e-5)
    assert tone_amplitude(output[4800:], 1000) > 0.1


def test_cli_wav_and_json(tmp_path: Path) -> None:
    t = np.arange(RATE // 5) / RATE
    samples = np.asarray(
        0.5 * (1 + 0.3 * np.cos(2 * np.pi * 1000 * t)) * np.exp(2j * np.pi * 7000 * t),
        dtype="<c8",
    )
    source = tmp_path / "signal.cf32"
    samples.tofile(source)
    wav = tmp_path / "signal.wav"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "rigplane.sdr.demod_tool",
            str(source),
            str(wav),
            "--sample-rate",
            "96000",
            "--center",
            "10000000",
            "--offset",
            "7000",
            "--mode",
            "AM",
            "--bandwidth",
            "8000",
            "--max-seconds",
            "0.105",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    metrics = DemodMetrics.from_json(result.stdout)
    assert metrics.signal_seconds == 0.105
    for seconds, ratio in (
        (metrics.cpu_seconds.core, metrics.cpu_seconds_per_signal_second.core),
        (metrics.cpu_seconds.modes, metrics.cpu_seconds_per_signal_second.modes),
    ):
        assert seconds >= 0
        assert ratio == pytest.approx(seconds / metrics.signal_seconds)
    assert wav.read_bytes()[:4] == b"RIFF"
    with wave.open(str(wav)) as audio:
        assert audio.getframerate() == AUDIO_RATE
        assert audio.getnframes() == 5760
        assert audio.getnchannels() == 1
        assert audio.getsampwidth() == 2
        pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2") / 32767
    assert_pcm_tone(pcm[1920:4800], 1000, 0.02)


def assert_pcm_tone(audio: np.ndarray, hz: float, minimum: float) -> None:
    spectrum = np.abs(np.fft.rfft((audio - np.mean(audio)) * np.hanning(len(audio))))
    frequencies = np.fft.rfftfreq(len(audio), 1 / AUDIO_RATE)
    assert abs(frequencies[np.argmax(spectrum)] - hz) <= AUDIO_RATE / len(audio)
    assert tone_amplitude(audio, hz) > minimum


@pytest.mark.parametrize("link", ["hard", "symbolic"])
def test_cli_rejects_same_inode(tmp_path: Path, link: str) -> None:
    source = tmp_path / "capture.cf32"
    original = np.asarray([0.5 + 0.25j] * 1920, dtype="<c8").tobytes()
    source.write_bytes(original)
    output = tmp_path / "result.wav"
    if link == "hard":
        output.hardlink_to(source)
    else:
        output.symlink_to(source)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "rigplane.sdr.demod_tool",
            str(source),
            str(output),
            "--sample-rate",
            str(RATE),
            "--center",
            "10000000",
            "--offset",
            "0",
            "--mode",
            "AM",
            "--bandwidth",
            "8000",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert source.read_bytes() == original
    assert result.returncode != 0
    assert "input and output must be different files" in result.stderr


def test_cli_flush_preserves_final_cw_burst(tmp_path: Path) -> None:
    t = np.arange(RATE // 5) / RATE
    source = tmp_path / "burst.cf32"
    np.asarray(0.2 * (t >= 0.19) * np.exp(2j * np.pi * 5400 * t), dtype="<c8").tofile(
        source
    )
    output = tmp_path / "burst.wav"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "rigplane.sdr.demod_tool",
            str(source),
            str(output),
            "--sample-rate",
            str(RATE),
            "--center",
            "10000000",
            "--offset",
            "5000",
            "--mode",
            "CW",
            "--bandwidth",
            "1200",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert DemodMetrics.from_json(result.stdout).signal_seconds == 0.2
    with wave.open(str(output)) as audio:
        pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2") / 32767
    tail = pcm[AUDIO_RATE // 5 :]
    assert tail.size >= 960
    assert_pcm_tone(tail, 1100, 0.01)


def test_metrics_json_round_trip() -> None:
    seconds: StageSeconds = {"core": 0.2, "modes": 0.4}
    ratio: StageSeconds = {"core": 0.1, "modes": 0.2}
    metrics = DemodMetrics(
        2.0,
        StageTiming.from_stage_seconds(seconds),
        StageTiming.from_stage_seconds(ratio),
    )
    assert DemodMetrics.from_json(metrics.to_json()) == metrics


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "{}",
        '{"signal_seconds": 1}',
        *[
            json.dumps(
                {
                    "signal_seconds": signal,
                    "cpu_seconds": timing,
                    "cpu_seconds_per_signal_second": ratio,
                }
            )
            for signal, timing, ratio in [
                (True, {"core": 0.1, "modes": 0.2}, {"core": 0.1, "modes": 0.2}),
                ("1", {"core": 0.1, "modes": 0.2}, {"core": 0.1, "modes": 0.2}),
                (1, {"core": 0.1}, {"core": 0.1, "modes": 0.2}),
                (1, {"core": "0.1", "modes": 0.2}, {"core": 0.1, "modes": 0.2}),
                (1, {"core": 0.1, "modes": 0.2}, {"core": 0.1}),
                (1, {"core": 0.1, "modes": 0.2}, {"core": 0.1, "modes": False}),
                (
                    float("nan"),
                    {"core": 0.1, "modes": 0.2},
                    {"core": 0.1, "modes": 0.2},
                ),
            ]
        ],
    ],
)
def test_metrics_json_rejects_invalid_contract(payload: str) -> None:
    with pytest.raises(ValueError):
        DemodMetrics.from_json(payload)


@pytest.mark.parametrize("rate", [48_000, 100_000, 2_000_000])
def test_core_blocks_match_full_rate_mix_and_fir(rate: int) -> None:
    rng = np.random.default_rng(5509)
    signal = np.asarray(
        (rng.normal(size=rate // 20) + 1j * rng.normal(size=rate // 20)) * 0.1,
        dtype=np.complex64,
    )
    offset = 7100.0
    width = 3000.0
    whole = DemodCore(rate, offset, width)
    expected = whole.process(signal)
    split = DemodCore(rate, offset, width)
    actual = np.concatenate(
        [split.process(signal[i : i + 777]) for i in range(0, len(signal), 777)]
    )
    np.testing.assert_allclose(actual, expected, atol=1e-6, rtol=0)

    stop = min(whole.output_rate_hz / 2 * 0.98, AUDIO_RATE / 2 * 0.98)
    taps = kaiser_lowpass(np, rate, min(width * 1.05, stop * 0.8), stop)
    mixed = signal * np.exp(-2j * np.pi * offset * np.arange(len(signal)) / rate)
    reference = np.convolve(mixed, taps, mode="full")[: len(signal) : whole.factor]
    np.testing.assert_allclose(expected, reference, atol=1e-6, rtol=0)


def test_core_two_stage_blocks_match_full_rate_mix_and_fir() -> None:
    """The planned second stage, pinned against plain full-rate convolution."""
    rate = 6_000_000
    offset = 7100.0
    width = 3000.0
    rng = np.random.default_rng(5787)
    signal = np.asarray(
        (rng.normal(size=rate // 20) + 1j * rng.normal(size=rate // 20)) * 0.1,
        dtype=np.complex64,
    )
    core = DemodCore(rate, offset, width)
    first, second = 25, 5  # the planner's split of 125 at this rate and width
    assert core.factor == first * second
    outputs = []
    start = 0
    index = 0
    sizes = (777, 13, 4096, 1, 999)
    while start < len(signal):
        stop_at = start + sizes[index % len(sizes)]
        outputs.append(core.process(signal[start:stop_at]))
        start, index = stop_at, index + 1
    actual = np.concatenate(outputs)

    stop = min(core.output_rate_hz / 2 * 0.98, AUDIO_RATE / 2 * 0.98)
    passed = min(width * 1.05, stop * 0.8)
    taps1 = kaiser_lowpass(np, rate, passed, rate / first * 0.49)
    taps2 = kaiser_lowpass(np, rate / first, passed, stop)
    mixed = signal * np.exp(-2j * np.pi * offset * np.arange(len(signal)) / rate)
    middle = np.convolve(mixed, taps1, mode="full")[: len(signal) : first]
    reference = np.convolve(middle, taps2, mode="full")[: len(middle) : second]
    np.testing.assert_allclose(actual, reference, atol=1e-6, rtol=0)


@pytest.mark.parametrize("tone", [700.0, 1100.0])
def test_cw_upper_sideband_tone_shift(tone: float) -> None:
    t = np.arange(RATE) / RATE
    receiver = Demodulator(RATE, 10_000_000, 0, "CW", 1200, agc=False, cw_tone_hz=tone)
    signal = 0.2 * np.exp(2j * np.pi * 400 * t) + 0.2 * np.exp(-2j * np.pi * 400 * t)
    audio = run_signal(receiver, signal)[AUDIO_RATE // 2 :]
    assert tone_amplitude(audio, tone + 400) > 0.08
    assert tone_amplitude(audio, abs(tone - 400)) < 0.01


def test_flush_partial_frame_and_end_of_stream() -> None:
    receiver = Demodulator(RATE, 10_000_000, 0, "AM", 8000, agc=False)
    samples = np.ones(1000, dtype=np.complex64)
    assert not receiver.process(IqBlock(samples, 10_000_000, RATE, 0.0))
    frames = receiver.flush()
    assert len(frames) == 1 and frames[0].shape == (960,)
    assert np.any(frames[0][:500])
    assert np.any(frames[0][500:600])
    assert np.all(frames[0][900:] == 0)
    assert receiver.input_samples == len(samples)
    assert receiver.flush() == []
    with pytest.raises(ValueError, match="flushed"):
        receiver.process(IqBlock(samples, 10_000_000, RATE, 0.0))


@pytest.mark.parametrize("rate", [2_000_000, 6_000_000, 10_000_000])
@pytest.mark.parametrize(
    ("mode", "bandwidth", "deviation"),
    [("NFM", 12_500, 3000), ("NFM", 25_000, 3000), ("WFM", 200_000, 40_000)],
)
def test_fm_tone_rates_and_chunk_independence(
    rate: int, mode: str, bandwidth: int, deviation: int
) -> None:
    t = np.arange(rate // 5) / rate
    offset = -350_000
    signal = np.asarray(
        np.exp(
            1j
            * (2 * np.pi * offset * t + deviation / 1000 * np.sin(2 * np.pi * 1000 * t))
        ),
        dtype=np.complex64,
    )

    def receive(block_size: int) -> tuple[Demodulator, np.ndarray]:
        receiver = Demodulator(
            rate,
            10_000_000,
            offset,
            mode,  # type: ignore[arg-type]
            bandwidth,
            agc=False,
        )
        frames = []
        for start in range(0, len(signal), block_size):
            frames.extend(
                receiver.process(
                    IqBlock(
                        signal[start : start + block_size],
                        10_000_000,
                        rate,
                        start / rate,
                    )
                )
            )
        frames.extend(receiver.flush())
        return receiver, np.concatenate(frames)

    receiver, reference = receive(rate // 50)
    _, split = receive(7919)
    np.testing.assert_allclose(split, reference, atol=2e-6, rtol=0)
    assert receiver.audio_rate_hz == AUDIO_RATE == MODES[mode].audio_rate_hz
    assert AUDIO_RATE // 5 < len(reference) <= AUDIO_RATE // 5 + 2 * 960
    assert len(reference) % 960 == 0
    assert receiver.input_samples == len(signal)
    audio = reference[4800:8640]
    spectrum = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
    dominant = np.fft.rfftfreq(len(audio), 1 / AUDIO_RATE)[np.argmax(spectrum)]
    assert abs(dominant - 1000) < 1
    assert sinad(audio, 1000) > 30
    assert 0.25 < tone_amplitude(audio, 1000) < 1.0


@pytest.mark.parametrize("deemphasis_us", [0.0, 75.0, 300.0])
@pytest.mark.parametrize(
    ("mode", "bandwidth", "deviation"),
    [("NFM", 12_500, 3000), ("WFM", 200_000, 40_000)],
)
def test_fm_deemphasis_response(
    deemphasis_us: float, mode: str, bandwidth: int, deviation: int
) -> None:
    rate = 240_000
    t = np.arange(rate // 5) / rate
    signal = np.asarray(
        np.exp(1j * deviation / 1000 * np.sin(2 * np.pi * 1000 * t)),
        dtype=np.complex64,
    )
    receiver = Demodulator(
        rate,
        10_000_000,
        0,
        mode,  # type: ignore[arg-type]
        bandwidth,
        agc=False,
        deemphasis_us=deemphasis_us,
    )
    audio = run_signal(receiver, signal, rate)[4800:8640]
    alpha = np.exp(-1 / (AUDIO_RATE * deemphasis_us * 1e-6)) if deemphasis_us else 0
    response = (1 - alpha) / abs(1 - alpha * np.exp(-2j * np.pi * 1000 / AUDIO_RATE))
    assert tone_amplitude(audio, 1000) == pytest.approx(
        deviation / MODES[mode].deviation_hz * response, rel=0.015
    )
    assert sinad(audio, 1000) > 30


@pytest.mark.parametrize("mode", ["NFM", "WFM"])
def test_cli_fm_modes(tmp_path: Path, mode: str) -> None:
    rate = 2_000_000
    t = np.arange(rate // 5) / rate
    deviation = 40_000 if mode == "WFM" else 3000
    source = tmp_path / "signal.cf32"
    np.asarray(
        np.exp(
            1j
            * (
                2 * np.pi * -350_000 * t
                + deviation / 1000 * np.sin(2 * np.pi * 1000 * t)
            )
        ),
        dtype="<c8",
    ).tofile(source)
    wav = tmp_path / "signal.wav"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "rigplane.sdr.demod_tool",
            str(source),
            str(wav),
            "--sample-rate",
            "2000000",
            "--center",
            "100000000",
            "--offset",
            "-350000",
            "--mode",
            mode,
            "--bandwidth",
            "200000" if mode == "WFM" else "25000",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert DemodMetrics.from_json(result.stdout).signal_seconds == 0.2
    with wave.open(str(wav)) as audio:
        assert audio.getframerate() == AUDIO_RATE
        assert AUDIO_RATE // 5 < audio.getnframes() <= AUDIO_RATE // 5 + 2 * 960
        assert audio.getnframes() % 960 == 0
        assert audio.getnchannels() == 1
        assert audio.getsampwidth() == 2
        pcm = np.frombuffer(audio.readframes(audio.getnframes()), dtype="<i2") / 32767
    assert_pcm_tone(pcm[4800:8640], 1000, 0.05)


@pytest.mark.parametrize("deemphasis_us", [-1, float("nan"), float("inf")])
def test_invalid_fm_deemphasis(deemphasis_us: float) -> None:
    with pytest.raises(ValueError, match="de-emphasis"):
        Demodulator(RATE, 10_000_000, 0, "NFM", 12_500, deemphasis_us=deemphasis_us)


def test_wfm_mono_rejects_pilot_and_stereo_subcarrier() -> None:
    rate = 2_000_000
    t = np.arange(rate // 5) / rate
    phase = sum(
        deviation / hz * np.sin(2 * np.pi * hz * t)
        for hz, deviation in [
            (1000, 30_000),
            (19_000, 6750),
            (37_000, 5000),
            (39_000, 5000),
        ]
    )
    signal = np.asarray(np.exp(1j * phase), dtype=np.complex64)
    receiver = Demodulator(rate, 10_000_000, 0, "WFM", agc=False)
    audio = run_signal(receiver, signal, rate)[4800:8640]
    assert 0.3 < tone_amplitude(audio, 1000) < 0.4
    assert sinad(audio, 1000) > 30
    for hz in (19_000, 11_000, 9000):
        assert tone_amplitude(audio, hz) < 0.001


@pytest.mark.parametrize("rate", [2_000_000, 6_000_000, 10_000_000])
def test_wideband_core_tiny_and_empty_blocks(rate: int) -> None:
    rng = np.random.default_rng(5510)
    signal = np.asarray(
        rng.normal(size=10_007) + 1j * rng.normal(size=10_007), dtype=np.complex64
    )
    whole = DemodCore(rate, 350_000, 100_000)
    expected = whole.process(signal)
    split = DemodCore(rate, 350_000, 100_000)
    assert split.process(signal[:0]).size == 0
    actual = np.concatenate(
        [
            split.process(signal[start : start + 17])
            for start in range(0, len(signal), 17)
        ]
    )
    np.testing.assert_allclose(actual, expected, atol=1e-6, rtol=0)
    assert whole.output_rate_hz == rate / whole.factor
    assert whole.output_rate_hz >= 250_000
