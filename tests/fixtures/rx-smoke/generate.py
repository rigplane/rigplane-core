#!/usr/bin/env python3
"""Generate the MOR-5313 audio_run fixtures (deterministic).

The fixtures model the two v3.6.0rc3 G7250 LAN 300 s runs: the silent first
attempt (0 client frames, yet the probe verdict was PASS — the bug) and its
clean repeat (32515 frames, PASS). Wire shapes come from the producer, not
from hand-written guesses (pre-review P1): the runtime envelopes go through
the real ``WebServer`` payload methods, sample states are
``AudioSessionState`` values, ``lastEvent`` blobs go through the real
``_audio_session_event_json`` serializer, bridge stats come from
``BridgeMetrics().to_dict()``, and the counters are derived with the probe's
own ``interesting_numbers`` matcher. Only the clock readings are synthetic
(fixed 1 s grid, fixed monotonic stamps). The derived counters are exactly
the two the rc3 runs recorded (``rx_underruns``/``tx_overruns``).

Regenerate: ``uv run python tests/fixtures/rx-smoke/generate.py`` (repo root;
needs the project environment for the producer imports).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from rigplane.audio._bridge_metrics import BridgeMetrics
from rigplane.audio.session import (
    AudioSession,
    AudioSessionEvent,
    AudioSessionState,
)
from rigplane.web.api_contract import RESPONSE_FIELD_CONTRACTS
from rigplane.web.server import WebServer, _audio_session_event_json

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]

SECONDS = 300.0
N_SAMPLES = 299  # one /api/v1/runtime read per second, starting at t=1 s
RX_LEVEL_DBFS = -96.0  # G7250 LAN audio level on those runs (no antenna)


def _load_probe() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "rx_rows", ROOT / "scripts" / "bench" / "rx_rows.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load_probe()


def _first_runtime() -> dict[str, Any]:
    """Build the first per-second runtime blob through the real producers.

    Calls the unbound ``WebServer`` payload methods (which read only their
    own slot) with a real ``AudioSession`` and the real ``BridgeMetrics``
    shape, mounted under the producer's runtime keys (``server.py`` runtime
    assembly: ``bridge`` — a required ``/api/v1/runtime`` key — and the
    conditional ``audioSession`` subtree). Partial doc: the two subtrees the
    verdict reads (no other runtime subtree carries silence/recovery counter
    names).
    """
    assert "bridge" in RESPONSE_FIELD_CONTRACTS["/api/v1/runtime"]["required"]
    session = AudioSession(None, bus=SimpleNamespace())
    session._state = AudioSessionState.RX_ONLY  # noqa: SLF001 — fixture tooling
    stats = BridgeMetrics().to_dict()
    return {
        "audioSession": WebServer._runtime_audio_session_payload(  # noqa: SLF001 — the producer
            SimpleNamespace(_radio=SimpleNamespace(_audio_session=session))
        ),
        "bridge": WebServer._runtime_bridge_payload(  # noqa: SLF001 — the producer
            SimpleNamespace(
                _audio_bridge=SimpleNamespace(stats=lambda: stats, running=True)
            )
        ),
    }


FIRST_RUNTIME = _first_runtime()


def _counters(first: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Derive the fixture counters with the probe's own name matcher.

    Both recorded runs were counter-stable (first == last), so each matched
    numeric path becomes a zero-delta entry — the shape the probe's row
    recomputes from its first/last runtime reads.
    """
    return {
        path: {"first": value, "last": value, "delta": 0}
        for path, value in sorted(probe.interesting_numbers(first).items())
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


COUNTERS = _counters(FIRST_RUNTIME)


def _event(state: AudioSessionState, timestamp: float) -> dict[str, Any]:
    """A lastEvent blob through the producer's serializer.

    ``reason="rx_silent"``/``leg="rx"`` are the producer's own call-site
    values (``AudioSession._emit``); the timestamps are synthetic.
    """
    return _audio_session_event_json(
        AudioSessionEvent(
            state=state, reason="rx_silent", leg="rx", timestamp=timestamp
        ),
        rx_silent=False,
    )


def _sample(
    index: int,
    *,
    state: AudioSessionState,
    last_event: dict[str, Any] | None,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "t_s": round(float(index + 1), 1),
        "rxSilent": False,
        "state": state.value,
        "lastEvent": last_event,
        "rx_level_dbfs": RX_LEVEL_DBFS,
        "numbers": {},  # per-second interesting counters: verdict-irrelevant
        "runtime": runtime,  # only the first sample keeps its runtime blob
    }


def _silent_samples() -> list[dict[str, Any]]:
    """299 samples flapping rx_only -> recovering on rx_silent (recorded shape)."""
    samples = [
        _sample(
            0,
            state=AudioSessionState.RX_ONLY,
            last_event=_event(AudioSessionState.RECOVERING, 1000.0),
            runtime=FIRST_RUNTIME,
        ),
        _sample(
            1,
            state=AudioSessionState.RECOVERING,
            last_event=_event(AudioSessionState.RECOVERING, 1005.0),
        ),
    ]
    samples += [
        _sample(index, state=AudioSessionState.RECOVERING, last_event=None)
        for index in range(2, N_SAMPLES)
    ]
    return samples


def _clean_samples() -> list[dict[str, Any]]:
    """299 steady rx_only samples (the clean repeat's shape)."""
    samples = [
        _sample(
            0,
            state=AudioSessionState.RX_ONLY,
            last_event=None,
            runtime=FIRST_RUNTIME,
        )
    ]
    samples += [
        _sample(index, state=AudioSessionState.RX_ONLY, last_event=None)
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
    assert set(COUNTERS) == {
        "bridge.stats.rx_underruns",
        "bridge.stats.tx_overruns",
    }, f"derived counters drifted from the recorded pair: {sorted(COUNTERS)}"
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
                "state": AudioSessionState.RX_ONLY.value,
                "lastEvent": silent_samples[0]["lastEvent"],
            },
            {
                "t_s": 2.0,
                "state": AudioSessionState.RECOVERING.value,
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
        transitions=[
            {"t_s": 1.0, "state": AudioSessionState.RX_ONLY.value, "lastEvent": None}
        ],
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
