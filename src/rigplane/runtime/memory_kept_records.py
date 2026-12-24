"""The memory records RigPlane replaced, kept on disk so they can be put back.

Each replaced record is one small file, durable before the radio is written
(MOR-6206). A file names the radio model, the slot and the record's own
fingerprint, so an undo after a restart finds exactly the bytes it asks for
and never another slot's.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

import platformdirs

from rigplane.core.memory_change import record_revision

__all__ = ["keep_record", "kept_record"]


def _directory() -> Path:
    return Path(platformdirs.user_state_path("rigplane")) / "memory-records"


def _path(model: str, group: int, channel: int, revision: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9-]+", "_", model)
    return _directory() / f"{slug}-{group}-{channel}-{revision}.json"


def keep_record(model: str, group: int, channel: int, record: bytes) -> str:
    """Store ``record`` durably and return its revision; ``OSError`` if not."""
    revision = record_revision(record)
    path = _path(model, group, channel, revision)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "model": model,
        "group": group,
        "channel": channel,
        "record": record.hex(),
        "saved_at": time.time(),
    }
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(document, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return revision


def kept_record(model: str, group: int, channel: int, revision: str) -> bytes | None:
    """The kept bytes with this revision, or ``None`` when there are none.

    A damaged file answers ``None``: its bytes no longer match the revision.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", revision):
        return None
    try:
        document = json.loads(
            _path(model, group, channel, revision).read_text(encoding="utf-8")
        )
        record = bytes.fromhex(document["record"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return record if record_revision(record) == revision else None
