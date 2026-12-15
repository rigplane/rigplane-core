"""Diagnostic upload handlers for the web UI.

Routes ``/api/v1/diagnose/{preview,send,save}`` and
``DELETE /api/v1/diagnose/preview/{preview_id}``.

Implements:
- Preview-bound CSRF token (single-use for ``send``; reusable for
  ``save`` and ``delete`` until expiry).
- Origin: no per-handler check — these routes are POST/DELETE, so the
  dispatch-level same-Origin rule (MOR-2881,
  :func:`rigplane.web.web_routing.dispatch_http_request`) covers them
  before any handler runs.
- Background sweeper that purges expired previews every 60s.
- API auth inheritance: the existing top-level token check in
  :func:`rigplane.web.web_routing.dispatch_http_request` already gates
  every ``/api/`` path, so this module does not duplicate it.

See spec §4.9 in
``docs/plans/2026-05-03-diagnostic-data-collection-design.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import tempfile
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from rigplane.diagnostics import (
    REDACTORS,
    BundleContext,
    BundleTooLarge,
    DiagnosticUploadError,
    ForbiddenContent,
    MetadataInvalid,
    NetworkError,
    RateLimited,
    ReportSubmitted,
    UploadFailed,
    build_bundle,
    upload_bundle,
)
from rigplane.scope.stats import ScopePipelineStats

from rigplane.diagnostics.upload import _resolve_endpoint  # noqa: TID251

__all__ = ["DiagnosticsHandler"]

logger = logging.getLogger(__name__)

PREVIEW_TTL_SECONDS = 600  # 10 minutes
_SWEEP_INTERVAL_SECONDS = 60


@dataclass
class _PreviewSession:
    preview_id: str
    csrf_token: str
    bundle_path: Path
    staging_dir: Path
    manifest: dict[str, Any]
    files: list[dict[str, Any]]
    total_size_bytes: int
    redactions_applied: list[str]
    endpoint_url: str
    metadata: dict[str, Any]
    filename: str
    created_at_unix: int
    # True after a send ATTEMPT (success or failure). The flag is set inside
    # the handler lock, before ``upload_bundle`` runs, to make the consumed
    # check atomic against concurrent sends. A failed upload therefore still
    # burns the CSRF — the caller must regenerate the preview to retry.
    consumed: bool = False

    def is_expired(self, now: int | None = None) -> bool:
        if now is None:
            now = int(time.time())
        return now - self.created_at_unix > PREVIEW_TTL_SECONDS


def _bundle_filename(now_unix: int) -> str:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now_unix))
    return f"rigplane-report-{ts}.zip"


def _discard_staging_dir(bundle_path: Path, staging_dir: Path) -> None:
    """Remove an unregistered bundle and its staging directory (best effort)."""
    try:
        if bundle_path.exists():
            bundle_path.unlink()
        staging_dir.rmdir()
    except OSError:
        pass


class DiagnosticsHandler:
    """Owns preview session state for ``/api/v1/diagnose/*`` endpoints.

    Sessions live for :data:`PREVIEW_TTL_SECONDS` and are swept by an
    asyncio task started lazily on the first preview (and explicitly via
    :meth:`stop` during server shutdown).
    """

    def __init__(self) -> None:
        self._sessions: dict[str, _PreviewSession] = {}
        self._lock = asyncio.Lock()
        self._sweeper_task: asyncio.Task[Any] | None = None

    async def start(self) -> None:
        """Spawn the expiry sweeper if not yet running."""
        if self._sweeper_task is None or self._sweeper_task.done():
            self._sweeper_task = asyncio.create_task(self._sweep_loop())

    async def stop(self) -> None:
        """Cancel the sweeper and clean up any remaining sessions."""
        task = self._sweeper_task
        self._sweeper_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        async with self._lock:
            for sess in list(self._sessions.values()):
                self._cleanup_session_files(sess)
            self._sessions.clear()

    async def _sweep_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_SWEEP_INTERVAL_SECONDS)
                await self._sweep_once()
        except asyncio.CancelledError:
            raise

    async def _sweep_once(self) -> int:
        now = int(time.time())
        expired_ids: list[str] = []
        async with self._lock:
            for pid, sess in list(self._sessions.items()):
                if sess.is_expired(now):
                    expired_ids.append(pid)
            for pid in expired_ids:
                sess = self._sessions.pop(pid)
                self._cleanup_session_files(sess)
        return len(expired_ids)

    def _cleanup_session_files(self, sess: _PreviewSession) -> None:
        try:
            sess.bundle_path.unlink(missing_ok=True)
        except OSError:
            logger.debug("diagnostics: bundle unlink failed for %s", sess.bundle_path)
        try:
            staging = sess.staging_dir
            if staging.exists():
                # Remove children then rmdir; we only put the zip there.
                for child in staging.iterdir():
                    try:
                        child.unlink()
                    except OSError:
                        pass
                staging.rmdir()
        except OSError:
            logger.debug("diagnostics: staging cleanup failed for %s", sess.staging_dir)

    # ------------------------------------------------------------------
    # Endpoint methods
    # ------------------------------------------------------------------

    async def handle_preview(
        self,
        body: dict[str, Any],
        radio: Any | None,
        config_dir: Path,
        log_dir: Path,
        *,
        scope_pipeline: ScopePipelineStats | None = None,
    ) -> dict[str, Any]:
        """Build a bundle and create a preview session.

        ``body`` accepts: ``description`` (str), ``issue_ref`` (str),
        ``email`` (str), ``callsign`` (str). Unknown keys are ignored.

        Cancellation-safe: if the caller goes away while the bundle builds,
        the worker is owned to completion and its staging directory removed.
        """
        await self.start()

        description = body.get("description")
        issue_ref = body.get("issue_ref")
        email = body.get("email")
        callsign = body.get("callsign")

        submission_id = str(uuid.uuid4())
        now_unix = int(time.time())

        ctx = BundleContext(
            radio=radio,
            config_dir=config_dir,
            log_dir=log_dir,
            user_description=description if isinstance(description, str) else None,
            issue_ref=issue_ref if isinstance(issue_ref, str) else None,
            contact_email=email if isinstance(email, str) and email else None,
            contact_callsign=(
                callsign if isinstance(callsign, str) and callsign else None
            ),
            submission_id=submission_id,
            generated_at_unix=now_unix,
        )

        staging_dir = Path(tempfile.mkdtemp(prefix="rigplane-report-"))
        filename = _bundle_filename(now_unix)
        bundle_path = staging_dir / filename

        worker: asyncio.Task[Path] = asyncio.ensure_future(
            asyncio.to_thread(build_bundle, ctx, bundle_path)
        )
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            # The request is gone (channel loss or deadline) but the worker
            # thread keeps writing: keep ownership until it finishes, then
            # remove the abandoned staging directory so no orphan is left.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            if not worker.cancelled():
                with contextlib.suppress(Exception):
                    worker.result()
            _discard_staging_dir(bundle_path, staging_dir)
            raise
        except Exception as exc:  # noqa: BLE001 — bubble up as 500
            # Session was never registered, just clean up.
            _discard_staging_dir(bundle_path, staging_dir)
            raise RuntimeError(f"bundle generation failed: {exc}") from exc

        if scope_pipeline is not None:
            add_scope = asyncio.create_task(
                asyncio.to_thread(_add_scope_pipeline, bundle_path, scope_pipeline)
            )
            try:
                await asyncio.shield(add_scope)
            except asyncio.CancelledError:
                while not add_scope.done():
                    try:
                        await asyncio.shield(add_scope)
                    except asyncio.CancelledError:
                        continue
                if not add_scope.cancelled():
                    with contextlib.suppress(Exception):
                        add_scope.result()
                _discard_staging_dir(bundle_path, staging_dir)
                raise
            except Exception:
                _discard_staging_dir(bundle_path, staging_dir)
                raise
        manifest, files, total_size = _read_zip_meta(bundle_path)
        endpoint_url = _resolve_endpoint(None)
        metadata = _metadata_from_manifest(manifest)

        preview_id = secrets.token_urlsafe(24)
        csrf_token = secrets.token_urlsafe(32)

        sess = _PreviewSession(
            preview_id=preview_id,
            csrf_token=csrf_token,
            bundle_path=bundle_path,
            staging_dir=staging_dir,
            manifest=manifest,
            files=files,
            total_size_bytes=total_size,
            redactions_applied=list(REDACTORS),
            endpoint_url=endpoint_url,
            metadata=metadata,
            filename=filename,
            created_at_unix=now_unix,
        )
        async with self._lock:
            self._sessions[preview_id] = sess

        return {
            "preview_id": preview_id,
            "csrf_token": csrf_token,
            "manifest": manifest,
            "files": files,
            "total_size_bytes": total_size,
            "redactions_applied": list(REDACTORS),
            "endpoint_url": endpoint_url,
        }

    async def handle_send(
        self,
        body: dict[str, Any],
        csrf_token: str,
    ) -> dict[str, Any]:
        """Upload the previewed bundle. CSRF is single-use on success."""
        preview_id = body.get("preview_id")
        consent = body.get("consent")
        if not isinstance(preview_id, str) or not preview_id:
            raise _ClientError(400, "preview_missing", "preview_id is required")
        if consent is not True:
            raise _ClientError(400, "consent_required", "consent must be true")

        async with self._lock:
            sess = self._sessions.get(preview_id)
            if sess is None or sess.is_expired():
                if sess is not None:
                    self._sessions.pop(preview_id, None)
                    self._cleanup_session_files(sess)
                raise _ClientError(
                    404, "preview_not_found", "preview not found or expired"
                )
            if sess.consumed:
                raise _ClientError(403, "csrf_missing", "CSRF token already consumed")
            if not _ct_eq(csrf_token, sess.csrf_token):
                raise _ClientError(403, "csrf_missing", "CSRF token invalid")
            # Atomic check-and-set: mark consumed BEFORE releasing the lock so
            # a concurrent send (double-click, retry) sees the consumed flag
            # and is rejected, even though upload_bundle() has not yet run.
            # If the upload then fails, the flag stays set — the caller must
            # regenerate the preview to retry. This is the documented contract.
            sess.consumed = True

        # Upload outside the lock — network call is slow.
        try:
            report = await upload_bundle(sess.bundle_path, sess.metadata)
        except (
            RateLimited,
            BundleTooLarge,
            ForbiddenContent,
            MetadataInvalid,
            NetworkError,
            UploadFailed,
            DiagnosticUploadError,
        ):
            raise

        return _report_to_dict(report)

    async def handle_save(
        self,
        body: dict[str, Any],
        csrf_token: str,
    ) -> tuple[bytes, str]:
        """Return ``(zip_bytes, filename)`` for a download response."""
        preview_id = body.get("preview_id")
        if not isinstance(preview_id, str) or not preview_id:
            raise _ClientError(400, "preview_missing", "preview_id is required")

        async with self._lock:
            sess = self._sessions.get(preview_id)
            if sess is None or sess.is_expired():
                if sess is not None:
                    self._sessions.pop(preview_id, None)
                    self._cleanup_session_files(sess)
                raise _ClientError(
                    404, "preview_not_found", "preview not found or expired"
                )
            if not _ct_eq(csrf_token, sess.csrf_token):
                raise _ClientError(403, "csrf_missing", "CSRF token invalid")
            bundle_path = sess.bundle_path
            filename = sess.filename

        data = await asyncio.to_thread(bundle_path.read_bytes)
        return data, filename

    async def handle_delete(
        self,
        preview_id: str,
        csrf_token: str,
    ) -> None:
        """Remove a session and its bundle file."""
        async with self._lock:
            sess = self._sessions.get(preview_id)
            if sess is None:
                # Idempotent — pretend it succeeded.
                return
            if not _ct_eq(csrf_token, sess.csrf_token):
                raise _ClientError(403, "csrf_missing", "CSRF token invalid")
            self._sessions.pop(preview_id, None)
            self._cleanup_session_files(sess)


# ----------------------------------------------------------------------
# Internal helpers
# ----------------------------------------------------------------------


class _ClientError(Exception):
    """Raised by handler methods to signal a client-visible error.

    The web routing layer translates this into an HTTP response.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        self.message = message
        super().__init__(message)


def _ct_eq(a: str | None, b: str | None) -> bool:
    """Constant-time string compare; accepts ``None``."""
    if not a or not b:
        return False
    try:
        ab = a.encode("utf-8")
        bb = b.encode("utf-8")
    except (AttributeError, UnicodeError):
        return False
    if len(ab) != len(bb):
        return False
    return secrets.compare_digest(ab, bb)


def _add_scope_pipeline(bundle_path: Path, stats: ScopePipelineStats) -> None:
    """Add a numeric-only snapshot to the existing report and its manifest."""
    payload = (json.dumps(asdict(stats), indent=2, sort_keys=True) + "\n").encode()
    temporary = bundle_path.with_suffix(".scope.tmp")
    try:
        with (
            zipfile.ZipFile(bundle_path) as source,
            zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as target,
        ):
            manifest = json.loads(source.read("manifest.json"))
            manifest.setdefault("contributors", []).append(
                {
                    "name": "scope_pipeline",
                    "files": ["stats.json"],
                    "size_bytes": len(payload),
                }
            )
            for item in source.infolist():
                if item.filename != "manifest.json":
                    target.writestr(item, source.read(item.filename))
            target.writestr("scope_pipeline/stats.json", payload)
            target.writestr("manifest.json", json.dumps(manifest, indent=2))
        temporary.replace(bundle_path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_zip_meta(
    bundle_path: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Return ``(manifest, files, total_uncompressed_size)`` for a ZIP."""
    import json as _json

    files: list[dict[str, Any]] = []
    total_size = 0
    manifest: dict[str, Any] = {}
    with zipfile.ZipFile(bundle_path, mode="r") as zf:
        for info in sorted(zf.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            files.append({"path": info.filename, "size": info.file_size})
            total_size += info.file_size
        try:
            manifest_bytes = zf.read("manifest.json")
            manifest = _json.loads(manifest_bytes.decode("utf-8"))
            if not isinstance(manifest, dict):
                manifest = {}
        except (KeyError, ValueError):
            manifest = {}
    return manifest, files, total_size


def _metadata_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Extract upload metadata from the bundle manifest.

    The upload server expects a small JSON document alongside the bundle
    (see ``upload_bundle``). We surface stable identification fields and
    nothing else.
    """
    meta: dict[str, Any] = {}
    if isinstance(manifest.get("schema_version"), str):
        meta["schema_version"] = manifest["schema_version"]
    if isinstance(manifest.get("submission_id"), str):
        meta["submission_id"] = manifest["submission_id"]
    if isinstance(manifest.get("generated_at_unix"), int):
        meta["generated_at_unix"] = manifest["generated_at_unix"]
    app = manifest.get("app")
    if isinstance(app, dict):
        meta["app"] = {
            k: v for k, v in app.items() if isinstance(k, str) and isinstance(v, str)
        }
    plat = manifest.get("platform")
    if isinstance(plat, dict):
        meta["platform"] = {
            k: v for k, v in plat.items() if isinstance(k, str) and isinstance(v, str)
        }
    if isinstance(manifest.get("issue_ref"), str):
        meta["issue_ref"] = manifest["issue_ref"]
    return meta


def _report_to_dict(report: ReportSubmitted) -> dict[str, Any]:
    return {
        "report_id": report.report_id,
        "support_url": report.support_url,
        "received_at_unix": report.received_at_unix,
        "auth_class": report.auth_class,
    }
