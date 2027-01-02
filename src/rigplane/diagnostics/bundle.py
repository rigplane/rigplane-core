"""Bundle assembler — orchestrates contributors, builds manifest, writes ZIP."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

from rigplane.diagnostics._discovery import discover
from rigplane.diagnostics._manifest import SCHEMA_VERSION, _Manifest
from rigplane.diagnostics.contributor import BundleContext
from rigplane.diagnostics.redaction import YieldPacer, redact_diagnostic_text

logger = logging.getLogger(__name__)


def build_bundle(
    ctx: BundleContext,
    output_path: Path,
    *,
    schema_version: str = SCHEMA_VERSION,
) -> Path:
    """Collect contributions, assemble manifest, write a zip at ``output_path``.

    Per-contributor failures are isolated: a raising ``contribute()`` is logged
    to ``manifest.warnings`` and the bundle is still produced. Returns the
    absolute path of the created zip.

    ``schema_version`` selects the wire contract. Defaults to the current
    canonical format (``rigplane-bundle-v2``); pass
    :data:`rigplane.diagnostics._manifest.SCHEMA_VERSION_V1` to emit the
    legacy ``icom-lan-bundle-v1`` format for backwards-compatibility tests.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as staging:
        staging_dir = Path(staging)
        manifest = _Manifest(ctx, schema_version=schema_version)
        pacer = YieldPacer()
        # Staging-relative path -> sha256 of members whose scrub after their
        # contributor ran was a no-op. Only those are zipped as-is; anything
        # else is scrubbed again at zip time, so nothing reaches the zip
        # unscrubbed.
        scrubbed: dict[str, str] = {}

        for contributor in discover():
            contributor_dir = staging_dir / contributor.name
            contributor_dir.mkdir(parents=True, exist_ok=True)
            try:
                contributor.contribute(ctx, contributor_dir)
                # Scrub every member through the bundle's own scrub, whatever
                # the contributor did — no opt-out.
                for entry in contributor_dir.rglob("*"):
                    if not entry.is_file():
                        continue
                    data = entry.read_bytes()
                    redacted = _scrub_member_data(data, pacer)
                    entry.write_bytes(redacted)
                    pacer.tick()
                    if redacted == data:
                        arcname = entry.relative_to(staging_dir).as_posix()
                        scrubbed[arcname] = hashlib.sha256(data).hexdigest()
                manifest.record_success(contributor, contributor_dir)
            except Exception as exc:  # noqa: BLE001 — per-contributor isolation
                logger.warning(
                    "diagnostics: contributor %s failed: %r", contributor.name, exc
                )
                manifest.record_warning(contributor, repr(exc))
                # Drop any partial files the contributor wrote before raising,
                # so the bundle does not archive half-written / inconsistent
                # output. Best-effort: cleanup failures are silent.
                try:
                    if contributor_dir.exists():
                        shutil.rmtree(contributor_dir)
                except Exception:  # noqa: BLE001 — best-effort cleanup
                    pass

        manifest.write(staging_dir / "manifest.json")
        return _zip_directory(staging_dir, output_path, scrubbed=scrubbed, pacer=pacer)


def _scrub_member_data(data: bytes, pacer: YieldPacer | None = None) -> bytes:
    """Scrub UTF-8 text; preserve binary attachments unchanged."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if "\x00" in text:
        return data
    return redact_diagnostic_text(text, pacer).encode("utf-8")


def _redacted_bytes(path: Path, pacer: YieldPacer | None = None) -> bytes:
    """Scrub UTF-8 text members; preserve binary attachments unchanged."""
    return _scrub_member_data(path.read_bytes(), pacer)


def _zip_member(
    entry: Path,
    source_dir: Path,
    scrubbed: dict[str, str] | None,
    pacer: YieldPacer | None = None,
) -> bytes:
    """Bytes to archive: as-is when still the recorded scrubbed bytes, else scrubbed now."""
    data = entry.read_bytes()
    if (
        scrubbed is not None
        and scrubbed.get(entry.relative_to(source_dir).as_posix())
        == hashlib.sha256(data).hexdigest()
    ):
        return data
    return _scrub_member_data(data, pacer)


def _zip_directory(
    source_dir: Path,
    output_path: Path,
    *,
    scrubbed: dict[str, str] | None = None,
    pacer: YieldPacer | None = None,
) -> Path:
    """Atomic-write a deflated zip of source_dir's contents to output_path.

    Members whose current bytes still match the recorded digest are zipped
    as-is; everything else — the manifest written after the contributor loop,
    changed files, third-party output — is scrubbed here, so nothing reaches
    the zip unscrubbed.
    """
    tmp = output_path.with_suffix(output_path.suffix + ".tmp")
    try:
        with zipfile.ZipFile(tmp, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for entry in sorted(source_dir.rglob("*")):
                if entry.is_file():
                    arcname = entry.relative_to(source_dir).as_posix()
                    zf.writestr(
                        arcname, _zip_member(entry, source_dir, scrubbed, pacer)
                    )
                    if pacer is not None:
                        pacer.tick()
        os.replace(tmp, output_path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise
    return output_path.resolve()
