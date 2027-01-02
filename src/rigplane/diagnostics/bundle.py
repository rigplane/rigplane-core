"""Bundle assembler — orchestrates contributors, builds manifest, writes ZIP."""

from __future__ import annotations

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
        # Staging-relative path -> (mtime_ns, size) of members already
        # scrubbed after their contributor ran. Unchanged members are zipped
        # as-is instead of scrubbed a second time.
        scrubbed: dict[str, tuple[int, int]] = {}

        def _record_scrubbed(entry: Path) -> None:
            try:
                stat = entry.stat()
            except OSError:
                return
            scrubbed[entry.relative_to(staging_dir).as_posix()] = (
                stat.st_mtime_ns,
                stat.st_size,
            )

        for contributor in discover():
            contributor_dir = staging_dir / contributor.name
            contributor_dir.mkdir(parents=True, exist_ok=True)
            try:
                contributor.contribute(ctx, contributor_dir)
                # Scrub every member through the bundle's own scrub, whatever
                # the contributor did — no opt-out. Unchanged members are then
                # zipped as-is instead of scrubbed a second time.
                for entry in contributor_dir.rglob("*"):
                    if not entry.is_file():
                        continue
                    entry.write_bytes(_redacted_bytes(entry, pacer))
                    pacer.tick()
                    _record_scrubbed(entry)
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


def _redacted_bytes(path: Path, pacer: YieldPacer | None = None) -> bytes:
    """Scrub UTF-8 text members; preserve binary attachments unchanged."""
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if "\x00" in text:
        return data
    return redact_diagnostic_text(text, pacer).encode("utf-8")


def _zip_member(
    entry: Path, source_dir: Path, scrubbed: dict[str, tuple[int, int]] | None
) -> bytes:
    """Bytes to archive: as-is when already scrubbed and unchanged, else scrubbed now."""
    if scrubbed:
        try:
            stat = entry.stat()
        except OSError:
            stat = None
        if stat is not None and scrubbed.get(
            entry.relative_to(source_dir).as_posix()
        ) == (stat.st_mtime_ns, stat.st_size):
            return entry.read_bytes()
    return _redacted_bytes(entry)


def _zip_directory(
    source_dir: Path,
    output_path: Path,
    *,
    scrubbed: dict[str, tuple[int, int]] | None = None,
    pacer: YieldPacer | None = None,
) -> Path:
    """Atomic-write a deflated zip of source_dir's contents to output_path.

    Members recorded in ``scrubbed`` and unchanged since (same mtime/size)
    are zipped as-is; everything else — the manifest written after the
    contributor loop, changed files, third-party output — is scrubbed here,
    so nothing reaches the zip unscrubbed.
    """
    tmp = output_path.with_suffix(output_path.suffix + ".tmp")
    try:
        with zipfile.ZipFile(tmp, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for entry in sorted(source_dir.rglob("*")):
                if entry.is_file():
                    arcname = entry.relative_to(source_dir).as_posix()
                    zf.writestr(arcname, _zip_member(entry, source_dir, scrubbed))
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
