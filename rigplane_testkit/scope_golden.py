"""Shared representation of a scope wire frame in golden JSON documents."""

from dataclasses import asdict
from typing import Any

from rigplane.scope.models import ScopeWireFrame


def scope_golden_document(frame: ScopeWireFrame) -> dict[str, Any]:
    document = asdict(frame)
    document["pixels"] = list(frame.pixels) if frame.pixels is not None else None
    for name in ("device_id", "levels", "audio_axis"):
        if document[name] is None:
            del document[name]
    return document
