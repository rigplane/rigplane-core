"""Regenerate the language-neutral fixtures with the production encoder."""

import json
import math
from dataclasses import replace
from pathlib import Path

from rigplane.scope.models import ScopeLevels, ScopeWireFrame
from rigplane.web.protocol import (
    ScopeEnableRequest,
    ScopeEnableResult,
    encode_scope_enable,
    encode_scope_enable_result,
    encode_scope_frame_v2,
)
from rigplane_testkit.scope_golden import scope_golden_document


def fixtures() -> dict[str, ScopeWireFrame]:
    base = ScopeWireFrame(
        "radio",
        "radio:main",
        0,
        14000000,
        14100000,
        14000000,
        14100000,
        4,
        bytes([0, 127, 128, 255]),
        False,
        7,
        42,
        1700000000123,
    )
    return {
        "radio": base,
        "audio_fft": replace(
            base,
            source="audio_fft",
            source_id="audio:rx",
            receiver=None,
            view_start_hz=14070000,
            view_end_hz=14073000,
            coverage_start_hz=14070000,
            coverage_end_hz=14073000,
        ),
        "iq_fft": replace(
            base, source="iq_fft", source_id="iq:main", receiver=None, sent_at_ms=None
        ),
        "iq_fft_levels": replace(
            base,
            source="iq_fft",
            source_id="iq:main",
            receiver=None,
            sent_at_ms=None,
            levels=ScopeLevels(255, -120.0, 0.5),
        ),
        "out_of_range": replace(
            base,
            out_of_range=True,
            pixels=None,
            coverage_start_hz=14000000,
            coverage_end_hz=14000000,
        ),
        "pixels_null": replace(base, pixels=None),
        "partial_coverage": replace(
            base, coverage_start_hz=14025000, coverage_end_hz=14075000
        ),
        "rigdeck_1024": replace(base, width=1024, pixels=bytes(range(256)) * 4),
        "desktop_2800": replace(
            base, width=2800, pixels=(bytes(range(256)) * 11)[:2800]
        ),
    }


def enable_documents() -> dict[str, object]:
    return {
        "request": json.loads(encode_scope_enable(ScopeEnableRequest())),
        "result": json.loads(
            encode_scope_enable_result(ScopeEnableResult(False, False, True))
        ),
        "scope_off": json.loads(
            encode_scope_enable_result(ScopeEnableResult(False, True, True))
        ),
        "output_off": json.loads(
            encode_scope_enable_result(ScopeEnableResult(True, False, True))
        ),
        "already_on": json.loads(
            encode_scope_enable_result(ScopeEnableResult(True, True, False))
        ),
    }


def levels_contract_document() -> dict[str, object]:
    cases = []
    base = {
        "level_max": ScopeLevels.LEVEL_MAX_MAX,
        "db_floor": -130.0,
        "db_per_step": 1.5,
    }
    values = {
        "level_max": (
            ScopeLevels.LEVEL_MAX_MIN - 1,
            ScopeLevels.LEVEL_MAX_MIN,
            ScopeLevels.LEVEL_MAX_MIN + 1,
            ScopeLevels.LEVEL_MAX_MAX - 1,
            ScopeLevels.LEVEL_MAX_MAX,
            ScopeLevels.LEVEL_MAX_MAX + 1,
            1.5,
            math.nan,
            math.inf,
            -math.inf,
        ),
        "db_floor": (0.0, -130.0, math.nan, math.inf, -math.inf),
        "db_per_step": (
            ScopeLevels.DB_PER_STEP_MIN_EXCLUSIVE,
            ScopeLevels.DB_PER_STEP_MIN_EXCLUSIVE - 1,
            2**-149,
            1.5,
            math.nan,
            math.inf,
            -math.inf,
        ),
    }
    for field, boundaries in values.items():
        for value in boundaries:
            levels = {**base, field: value}
            try:
                ScopeLevels(**levels)
            except ValueError:
                accepted = False
            else:
                accepted = True
            maximum = levels["level_max"]
            wire_representable = type(maximum) is int and (
                ScopeLevels.LEVEL_MAX_MIN <= maximum <= ScopeLevels.LEVEL_MAX_MAX
            )
            cases.append(
                {
                    "name": f"{field}={value}",
                    "levels": {
                        key: str(number) if not math.isfinite(number) else number
                        for key, number in levels.items()
                    },
                    "accepted": accepted,
                    # An out-of-domain integer cannot exist in a uint8 TLV.
                    "wireRepresentable": wire_representable,
                }
            )
    return {
        "levelMax": {
            "min": ScopeLevels.LEVEL_MAX_MIN,
            "max": ScopeLevels.LEVEL_MAX_MAX,
        },
        "dbPerStep": {"exclusiveMin": ScopeLevels.DB_PER_STEP_MIN_EXCLUSIVE},
        "finiteFields": list(ScopeLevels.FINITE_FIELDS),
        "cases": cases,
    }


def generate(destination: Path) -> None:
    destination.joinpath("levels-contract.json").write_text(
        json.dumps(levels_contract_document(), indent=2, allow_nan=False) + "\n"
    )
    destination.joinpath("enable-control.json").write_text(
        json.dumps(enable_documents(), separators=(",", ":")) + "\n"
    )
    for name, frame in fixtures().items():
        destination.joinpath(name + ".bin").write_bytes(encode_scope_frame_v2(frame))
        fields = scope_golden_document(frame)
        # One line per sidecar: pixels stay a JSON array (same contract),
        # just without the one-number-per-line pretty printing.
        destination.joinpath(name + ".json").write_text(
            json.dumps(fields, separators=(",", ":")) + "\n"
        )


if __name__ == "__main__":
    generate(Path(__file__).parent)
