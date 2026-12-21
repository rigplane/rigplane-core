"""Smoke the standalone audio capture command on a single case."""

import json
from pathlib import Path
import subprocess
import sys

import pytest


def test_audio_zoom_capture_command(tmp_path):
    pytest.importorskip("PIL")
    script = (
        Path(__file__).resolve().parents[2] / "scripts/bench/audio_zoom_captures.py"
    )
    subprocess.run(
        [sys.executable, str(script), "--output", str(tmp_path), "--case", "cw-50"],
        check=True,
    )
    receipt = json.loads((tmp_path / "cw-50.json").read_text())
    assert receipt["frames"] == 60
    assert receipt["first_valid_frame_ms"] > 0
    assert receipt["coverage"][0] < receipt["peak_hz"] < receipt["coverage"][1]
    assert (tmp_path / "cw-50.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
