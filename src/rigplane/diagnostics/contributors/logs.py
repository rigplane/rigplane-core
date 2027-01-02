"""Logs contributor — copy rotating log files into the bundle, scrubbed in one pass."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from rigplane.diagnostics.redaction import (  # noqa: TID251 — same package, exact pattern reuse
    _PRIVATE_KEY_BLOCK,
    YieldPacer,
    redact_credentials,
    redact_diagnostic_text,
    redact_ips,
    redact_paths,
    redact_tokens,
)

if TYPE_CHECKING:
    from rigplane.diagnostics.contributor import BundleContext


logger = logging.getLogger(__name__)


_LOG_BASENAMES: tuple[str, ...] = (
    "rigplane.log",
    "rigplane.log.1",
    "rigplane.log.2",
)

# A scrub piece holds at most this many log lines; no regex ever sees more
# (single unsplittable lines and correctness-bound extensions excepted).
_SCRUB_LINES_PER_PIECE = 200
# How far back from the pending end to look for a cross-line secret opener.
_TAIL_SCAN_CHARS = 1024

# Triggers whose whole-text match can span a line boundary (their gap admits
# newlines): password/Bearer/token/aws families. The match can only cross a
# flush point placed right after trigger + separator + trailing whitespace,
# so a piece ending that way is held back, never split.
_TRAILING_OPENER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:passw(?:ord|d)?|pwd|bearer|token|api[_-]?key|apikey"
    r"|aws_(?:access_key_id|secret_access_key))\s*[=:]?\s*$",
    re.IGNORECASE,
)

_PEM_BEGIN_MARKER = "-----BEGIN"
_PEM_END_MARKER = "-----END"
_PEM_KEY_MARKER = "PRIVATE KEY-----"


def _redact_line(line: str) -> str:
    return redact_credentials(redact_ips(redact_paths(line)))


def _split_lines_keepends(text: str) -> list[str]:
    """Split on ``\\n`` exactly like text-mode file iteration (post-universal-newlines)."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _find_open_pem_begin(pending: str) -> int | None:
    """Offset of a PEM BEGIN block with no real END after it, else None.

    String pre-filter first; the real block pattern decides close exactly,
    so a prose mention of the markers only ever holds back more, never less.
    """
    search_from = 0
    while True:
        begin = pending.find(_PEM_BEGIN_MARKER, search_from)
        if begin == -1:
            return None
        match = _PRIVATE_KEY_BLOCK.search(pending, begin)
        if match is None:
            return begin
        search_from = match.end()


def _safe_flush_end(pending: str) -> int:
    """Split offset: ``pending[:n]`` may be scrubbed now, ``pending[n:]`` is held.

    Only splits where no whole-text match can cross: never inside an open PEM
    block (handled by the caller), and never right after a cross-line secret
    opener (``password =`` + ``\\n`` + value still to come).
    """
    if not pending:
        return 0
    window_start = max(0, len(pending) - _TAIL_SCAN_CHARS)
    tail = pending[window_start:]
    found = _TRAILING_OPENER_RE.search(tail)
    if found is None:
        if window_start > 0 and not tail.strip():
            return 0  # all-whitespace tail: cannot see past it, hold everything
        return len(pending)
    if window_start > 0 and found.start() == 0:
        return 0  # trigger possibly cut by the window edge: hold everything
    return window_start + found.start()


def _scrub_nonjson_pieces(p1_lines: list[str], pacer: YieldPacer) -> str:
    """Level-2 scrub (``tokens(credentials(.))``) in bounded line pieces.

    Pieces split only at :func:`_safe_flush_end` points, so the joined result
    is byte-identical to scrubbing the whole text at once.
    """
    out: list[str] = []
    pending = ""
    open_begin: int | None = None
    for group_start in range(0, len(p1_lines), _SCRUB_LINES_PER_PIECE):
        group_text = "".join(
            p1_lines[group_start : group_start + _SCRUB_LINES_PER_PIECE]
        )
        pending += group_text
        if open_begin is None:
            if _PEM_BEGIN_MARKER in group_text:
                open_begin = _find_open_pem_begin(pending)
        elif _PEM_END_MARKER in group_text and _PEM_KEY_MARKER in group_text:
            open_begin = _find_open_pem_begin(pending)
        cut = open_begin if open_begin is not None else _safe_flush_end(pending)
        if cut > 0:
            out.append(redact_tokens(redact_credentials(pending[:cut])))
            pacer.tick()
            pending = pending[cut:]
            if open_begin is not None:
                open_begin -= cut
    if pending:
        out.append(redact_tokens(redact_credentials(pending)))
        pacer.tick()
    return "".join(out)


def scrub_log_text(raw_text: str, pacer: YieldPacer) -> str:
    """Fully scrubbed log text, byte-identical to the old line + 2x whole passes."""
    lines = _split_lines_keepends(raw_text)
    p1_lines: list[str] = []
    for group_start in range(0, len(lines), _SCRUB_LINES_PER_PIECE):
        p1_lines.extend(
            _redact_line(line)
            for line in lines[group_start : group_start + _SCRUB_LINES_PER_PIECE]
        )
        pacer.tick()
    if any("\x00" in line for line in p1_lines):
        return "".join(p1_lines)  # as _redacted_bytes: NUL members pass through
    joined = "".join(p1_lines)
    try:
        json.loads(joined)
    except ValueError:
        return _scrub_nonjson_pieces(p1_lines, pacer)
    return redact_diagnostic_text(joined)


def _scrub_log_file(src: Path, tmp: Path, pacer: YieldPacer) -> None:
    """Write the fully scrubbed copy of one log to ``tmp`` (raises OSError)."""
    raw = src.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    tmp.write_text(scrub_log_text(text, pacer), encoding="utf-8")


class LogsContributor:
    """Emits ``logs/rigplane.log{,.1,.2}`` — rotating logs, scrubbed in one pass."""

    name = "logs"

    # Bundle-level marker (read via getattr with a False default): files this
    # contributor wrote are already fully scrubbed, so the bundle only records
    # their stat and skips its own scrub while they are unchanged.
    outputs_prescrubbed = True

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        log_dir = ctx.log_dir
        if not log_dir.exists() or not log_dir.is_dir():
            return  # nothing to copy; bundle assembler records empty dir
        pacer = YieldPacer()
        for basename in _LOG_BASENAMES:
            src = log_dir / basename
            if not src.exists() or not src.is_file():
                continue
            dst = output_dir / basename
            tmp = dst.with_suffix(dst.suffix + ".tmp")
            try:
                _scrub_log_file(src, tmp, pacer)
                os.replace(tmp, dst)
            except OSError as exc:
                # Never fall back to an unredacted copy — that would leak PII.
                # Best-effort cleanup of the partial tmp file; leave dst absent.
                logger.warning("logs contributor: failed to copy %s: %r", src, exc)
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
