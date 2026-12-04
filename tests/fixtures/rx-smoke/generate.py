#!/usr/bin/env python3
"""Generate the MOR-5313 audio_run fixtures (deterministic, stdlib only).

The fixtures model the two v3.6.0rc3 G7250 LAN 300 s runs: the silent first
attempt (0 client frames, yet the probe verdict was PASS — the bug) and its
clean repeat (32515 frames, PASS). Verdict-relevant values (frames, elapsed,
samples, errors, counters, closed) follow the recorded runs; verdict-
irrelevant payloads (per-second runtime blobs, ws texts) are minimal
placeholders — the probe's verdict never reads them. The counter paths are
the real ``/api/v1/runtime`` names the probe matched on those runs.

Regenerate: ``python3 tests/fixtures/rx-smoke/generate.py`` (from repo root).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

SECONDS = 300.0
N_SAMPLES = 299  # one /api/v1/runtime read per second, starting at t=1 s
RX_LEVEL_DBFS = -96.0  # G7250 LAN audio level on those runs (no antenna)

# The numeric silence/recovery counters the probe diffed on both runs
# (bridge.stats.* — neither name matches "reopen", so the reopen delta
# of both fixtures is None, as recorded).
COUNTERS: dict[str, dict[str, int]] = {
    "bridge.stats.rx_underruns": {"first": 0, "last": 0, "delta": 0},
    "bridge.stats.tx_overruns": {"first": 0, "last": 0, "delta": 0},
}

# First per-second sample's runtime blob: carries the counters' "first"
# values so the probe recomputes COUNTERS from it plus a last-read built
# from the counters' "last" values (see tests/test_rx_rows_audio_run.py).
FIRST_RUNTIME: dict[str, Any] = {
    "audioSession": {"state": "rx_only", "rxSilent": False},
    "bridge": {"stats": {"rx_underruns": 0, "tx_overruns": 0}},
}


def _sample(
    index: int,
    *,
    state: str,
    last_event: dict[str, Any] | None,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "t_s": round(float(index + 1), 1),
        "rxSilent": False,
        "state": state,
        "lastEvent": last_event,
        "rx_level_dbfs": RX_LEVEL_DBFS,
        "numbers": {},  # per-second interesting counters: verdict-irrelevant
        "runtime": runtime,  # only the first sample keeps its runtime blob
    }


def _silent_samples() -> list[dict[str, Any]]:
    """299 samples flapping rx_only -> recovering on rx_silent (recorded shape)."""
    first_event = {
        "state": "recovering",
        "reason": "rx_silent",
        "leg": "rx",
        "timestamp": 1000.0,
        "rxSilent": False,
    }
    second_event = {**first_event, "timestamp": 1005.0}
    samples = [
        _sample(0, state="rx_only", last_event=first_event, runtime=FIRST_RUNTIME),
        _sample(1, state="recovering", last_event=second_event),
    ]
    samples += [
        _sample(index, state="recovering", last_event=None)
        for index in range(2, N_SAMPLES)
    ]
    return samples


def _clean_samples() -> list[dict[str, Any]]:
    """299 steady rx_only samples (the clean repeat's shape)."""
    samples = [_sample(0, state="rx_only", last_event=None, runtime=FIRST_RUNTIME)]
    samples += [
        _sample(index, state="rx_only", last_event=None)
        for index in range(1, N_SAMPLES)
    ]
    return samples


def _document(
    *,
    frames: int,
    elapsed_s: float,
    first_len: int | None,
    client_dbfs: dict[str, Any],
    samples: list[dict[str, Any]],
    transitions: list[dict[str, Any]],
) -> dict[str, Any]:
    # Key order mirrors what the probe saves (result, then transitions/counters).
    return {
        "frames": frames,
        "seconds": SECONDS,
        "elapsed_s": elapsed_s,
        "first_len": first_len,
        "texts": [],  # ws text traffic: verdict-irrelevant
        "client_dbfs": client_dbfs,
        "gaps_over_1s": [],
        "closed": None,
        "samples": samples,
        "transitions": transitions,
        "counters": COUNTERS,
    }


def main() -> None:
    silent_samples = _silent_samples()
    silent = _document(
        frames=0,
        elapsed_s=300.0,
        first_len=None,
        client_dbfs={"min": None, "max": None, "n": 0},
        samples=silent_samples,
        transitions=[
            {
                "t_s": 1.0,
                "state": "rx_only",
                "lastEvent": silent_samples[0]["lastEvent"],
            },
            {
                "t_s": 2.0,
                "state": "recovering",
                "lastEvent": silent_samples[1]["lastEvent"],
            },
        ],
    )
    clean_samples = _clean_samples()
    clean = _document(
        frames=32515,
        elapsed_s=300.01,
        first_len=1372,
        client_dbfs={"min": -120.0, "max": -120.0, "n": 1301},
        samples=clean_samples,
        transitions=[{"t_s": 1.0, "state": "rx_only", "lastEvent": None}],
    )
    for name, document in (
        ("audio-run-silent.json", silent),
        ("audio-run-clean.json", clean),
    ):
        # indent=1 matches the probe's save(); the trailing newline is repo convention.
        (HERE / name).write_text(
            json.dumps(document, indent=1) + "\n", encoding="utf-8"
        )
    print(f"wrote {HERE / 'audio-run-silent.json'} and {HERE / 'audio-run-clean.json'}")


if __name__ == "__main__":
    main()
