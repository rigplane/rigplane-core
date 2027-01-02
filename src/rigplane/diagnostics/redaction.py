"""PII redaction utilities for diagnostic bundles.

Module-level regex patterns for safety: pre-compiled, no per-call cost.
Redactors are pure functions for text and structured configuration values.

Used by built-in contributors and exported for Pro extensions.
"""

from __future__ import annotations

import ipaddress
import json
import re
from time import monotonic, sleep
from typing import Any

# --- Paths ----------------------------------------------------------

# /Users/<user>/...  (macOS), /home/<user>/...  (Linux), C:\Users\<user>\...  (Windows).
# Negative lookbehind `(?<![/:\w])` skips URL contexts (e.g. ``https://.../Users/...``)
# and avoids matching ``/Users`` when preceded by ``/``, ``:`` or a word character.
_PATH_UNIX = re.compile(r"(?<![/:\w])(/(?:Users|home))/[^/\s\"']+")
_PATH_WIN = re.compile(r"([A-Za-z]:\\Users\\)[^\\\s\"']+", re.IGNORECASE)


def redact_paths(text: str) -> str:
    """Replace home-directory prefixes with ``<USER>``.

    Examples
    --------
    /Users/moroz/foo  →  /Users/<USER>/foo
    /home/sergey/bar  →  /home/<USER>/bar
    C:\\Users\\Bob\\baz → C:\\Users\\<USER>\\baz
    """
    if not text:
        return ""
    text = _PATH_UNIX.sub(r"\1/<USER>", text)
    text = _PATH_WIN.sub(r"\1<USER>", text)
    return text


# --- IP addresses ---------------------------------------------------

# IPv4 octets (0-255). RFC 1918 + loopback are kept (radio LAN address).
_IPV4 = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)
# Permissive IPv6 candidate matcher. We then validate via ``ipaddress`` —
# the regex only finds plausible substrings (``::``-compressed and full forms);
# stdlib determines if it's a real address and whether it's private/loopback.
#
# Boundary handling: trailing ``\b`` does NOT fire after a final ``:`` because
# ``:`` is non-word — ``\b`` requires a word/non-word transition. Use
# ``(?![\w:])`` instead so trailing-``::`` forms (``2001:db8::``,
# ``2607:f8b0:4002::``) match in full without leaking. Without this, alt 1
# greedily matched the leading ``2607:f8b0:4002`` prefix, which is not a
# valid IP and was passed through unchanged.
_IPV6 = re.compile(
    r"\b(?:[A-Fa-f0-9]{1,4}(?::[A-Fa-f0-9]{0,4}){2,7})(?![\w:])"
    r"|"
    r"\b(?:[A-Fa-f0-9]{1,4}:){1,7}:(?:[A-Fa-f0-9]{1,4})?(?![\w:])"
    r"|"
    r"\b::(?:[A-Fa-f0-9]{1,4}(?::[A-Fa-f0-9]{1,4})*)?\b"
)

_RFC1918_PREFIXES = ("10.", "192.168.", "127.")
# 172.16.x – 172.31.x
_RFC1918_172 = re.compile(r"^172\.(1[6-9]|2\d|3[01])\.")

# IPv6 ULA range (fc00::/7 covers fd00::/8 and fc00::/8). Loopback ``::1`` and
# link-local ``fe80::/10`` are detected via ``IPv6Address.is_loopback`` /
# ``is_link_local``. We deliberately do NOT use ``is_private`` because Python's
# stdlib classifies the RFC 3849 documentation range ``2001:db8::/32`` as
# private; for diagnostic redaction those are public-shaped and must redact.
_ULA_V6 = ipaddress.IPv6Network("fc00::/7")


def _is_private_ipv4(ip: str) -> bool:
    if any(ip.startswith(p) for p in _RFC1918_PREFIXES):
        return True
    return bool(_RFC1918_172.match(ip))


def redact_ips(text: str) -> str:
    """Replace public IPv4/IPv6 addresses with ``<IP>``; keep private/LAN.

    RFC 1918 private (10/8, 172.16/12, 192.168/16), loopback (127.x),
    and IPv6 link-local (fe80::/10) / ULA (fd::/8) / loopback (::1) are
    kept — they're the radio's address and the local network, useful
    for triage.
    """
    if not text:
        return ""

    def _v4(match: re.Match[str]) -> str:
        ip = match.group(0)
        return ip if _is_private_ipv4(ip) else "<IP>"

    def _v6(match: re.Match[str]) -> str:
        candidate = match.group(0)
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            return candidate  # not a valid IP — leave it alone
        if not isinstance(addr, ipaddress.IPv6Address):
            return candidate
        if addr.is_loopback or addr.is_link_local or addr in _ULA_V6:
            return candidate
        return "<IP>"

    text = _IPV4.sub(_v4, text)
    text = _IPV6.sub(_v6, text)
    return text


# --- Credentials ----------------------------------------------------

# password=, pwd=, passwd= (case-insensitive). Match value up to whitespace or end.
_PASSWORD_KV = re.compile(r"\b(passw(?:ord|d)?|pwd)\s*[=:]\s*\S+", re.IGNORECASE)
# Also match quoted Authorization headers in exception reprs. Stop at enclosing
# quotes/delimiters so scrubbing a value cannot consume the surrounding text.
_BEARER = re.compile(r"\b(Bearer)\s+[^\s\"',;<>}\]]+", re.IGNORECASE)
# AWS keys
_AWS_KEY = re.compile(
    r"\b(aws_(?:access_key_id|secret_access_key))\s*[=:]\s*\S+",
    re.IGNORECASE,
)
# Raw activation codes (per license-authority-v0)
_ACTIVATION_CODE = re.compile(r"\bcode_[A-Z0-9]{26}\b")
# PEM private key blocks. The header and footer are defined once; the block
# pattern is built from them so the open-block hold (below) and the redactor
# can never drift apart.
_PRIVATE_KEY_BEGIN = (
    r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY-----"
)
_PRIVATE_KEY_END = (
    r"-----END (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY-----"
)
_PRIVATE_KEY_BLOCK = re.compile(_PRIVATE_KEY_BEGIN + r"[\s\S]*?" + _PRIVATE_KEY_END)
_PRIVATE_KEY_BEGIN_RE = re.compile(_PRIVATE_KEY_BEGIN)
_ENCODED_CONFIG_VALUE = re.compile(r"[A-Za-z0-9+/_-]+={0,2}")


def _redact_credential_values(text: str) -> str:
    """Credential sub-patterns only, without the whole-text encoded-value rule."""
    text = _PASSWORD_KV.sub(r"\1=<REDACTED>", text)
    text = _BEARER.sub(r"\1 <REDACTED>", text)
    text = _AWS_KEY.sub(r"\1=<REDACTED>", text)
    text = _ACTIVATION_CODE.sub("<ACTIVATION_CODE>", text)
    text = _PRIVATE_KEY_BLOCK.sub("<PRIVATE KEY REDACTED>", text)
    return text


def redact_credentials(text: str) -> str:
    """Redact credentials and standalone encoded strings over 200 characters.

    The encoded-value rule applies to the whole text only: piecewise callers
    use :func:`_redact_credential_values` so a piece that happens to be one
    long encoded run is never redacted on its own.
    """
    if not text:
        return ""
    if len(text) > 200 and _ENCODED_CONFIG_VALUE.fullmatch(text):
        return "<REDACTED>"
    return _redact_credential_values(text)


# --- Structured configuration ---------------------------------------

# Preserve the config contributor's existing exact-key removal contract.
_DROPPED_CONFIG_KEYS = frozenset({"password", "pwd", "secret", "token"})
_SENSITIVE_CONFIG_KEY_PARTS = (
    "password",
    "pwd",
    "passwd",
    "secret",
    "token",
    "bearer",
    "entitlement",
    "signature",
    "credential",
    "apikey",
    "privatekey",
)
_CONFIG_KEY_SEPARATORS = re.compile(r"[^a-z0-9]")
_CONFIG_KEY_WORDS = re.compile(r"[a-z0-9]+")


def redact_config(value: Any) -> Any:
    """Sanitise nested TOML values before diagnostic JSON serialisation.

    Drop the four historically omitted keys; mask other credential-named
    fields using case/separator-insensitive substring matching. A standalone
    ``key`` or first/last separator-delimited ``key`` component is also masked
    (including benign ``key_id``, ``key_repeat`` and ``ptt_key``). Names such as
    ``keyboard_layout``, ``monkey`` and ``hotkey`` are preserved. Long encoded
    values are masked even under neutral keys, protecting support exports
    against signed envelopes whose field names are unknown to the denylist.
    """
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key.lower() in _DROPPED_CONFIG_KEYS:
                continue
            normalised = _CONFIG_KEY_SEPARATORS.sub("", key.lower())
            words = _CONFIG_KEY_WORDS.findall(key.lower())
            result[key] = (
                "<REDACTED>"
                if (
                    any(part in normalised for part in _SENSITIVE_CONFIG_KEY_PARTS)
                    or (words and (words[0] == "key" or words[-1] == "key"))
                )
                else redact_config(item)
            )
        return result
    if isinstance(value, list):
        return [redact_config(item) for item in value]
    if isinstance(value, str):
        return redact_tokens(redact_credentials(value))
    return value


def redact_diagnostic_text(text: str, pacer: YieldPacer | None = None) -> str:
    """Scrub contributor text, preserving JSON structure through value redaction.

    Plain logs use the existing credential/token redactors applied in bounded
    pieces (byte-identical to the whole-text pass); JSON uses the nested
    key/value policy as TOML summaries. Leave unchanged text byte-for-byte intact.
    """
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return redact_nonjson_pieces(text, pacer)
    redacted = redact_config(parsed)
    if redacted == parsed:
        return text
    return json.dumps(redacted, indent=2, sort_keys=True) + "\n"


# --- Bounded piecewise scrub (non-JSON text) --------------------------
#
# The level-2 scrub (``tokens(credentials(.))``) applied in bounded line
# pieces, so no regex ever sees a whole multi-MiB member. Pieces split only
# at points where no whole-text match can cross (see :func:`_safe_flush_end`
# and the open-block hold), so the joined result is byte-identical to
# scrubbing the whole text at once — except the >200-character encoded-value
# rule, which is checked on the whole text up front and never per piece.

# A scrub piece holds at most this many lines; no regex ever sees more
# (single unsplittable lines and correctness-bound extensions excepted).
# Size tuned with a real Core process and a CAT client (MOR-7232).
_SCRUB_LINES_PER_PIECE = 50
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

# Substrings gating the open-block rescan: a group can only close a held
# private-key block when it mentions a PEM end next to a private-key marker.
_PEM_END_MARKER = "-----END"
_PEM_KEY_MARKER = "PRIVATE KEY-----"


def _split_lines_keepends(text: str) -> list[str]:
    """Split on ``\\n`` exactly like text-mode file iteration (post-universal-newlines)."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _find_open_pem_begin(pending: str) -> int | None:
    """Offset of an unclosed real private-key header in ``pending``, else None.

    Only a header matching the exact alternatives of :data:`_PRIVATE_KEY_BLOCK`
    holds the rest back — a ``-----BEGIN CERTIFICATE-----`` in a log never
    does. A closed block is skipped; an unterminated header holds everything
    from the header on.
    """
    search_from = 0
    while True:
        header = _PRIVATE_KEY_BEGIN_RE.search(pending, search_from)
        if header is None:
            return None
        block = _PRIVATE_KEY_BLOCK.match(pending, header.start())
        if block is None:
            return header.start()
        search_from = block.end()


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


def _scrub_piece(text: str) -> str:
    """One bounded piece: token and credential values, never the encoded rule."""
    return redact_tokens(_redact_credential_values(text))


def redact_nonjson_pieces(text: str, pacer: YieldPacer | None = None) -> str:
    """Level-2 scrub (``tokens(credentials(.))``) of non-JSON text in pieces.

    Byte-identical to ``redact_tokens(redact_credentials(text))`` on the whole
    text, except the >200-character encoded-value rule applies to the whole
    text only: a piece that happens to be one long encoded run is kept.
    """
    if not text:
        return ""
    if len(text) > 200 and _ENCODED_CONFIG_VALUE.fullmatch(text):
        return "<REDACTED>"
    if pacer is None:
        pacer = YieldPacer()
    out: list[str] = []
    pending = ""
    open_begin: int | None = None
    lines = _split_lines_keepends(text)
    for group_start in range(0, len(lines), _SCRUB_LINES_PER_PIECE):
        group_text = "".join(lines[group_start : group_start + _SCRUB_LINES_PER_PIECE])
        pending += group_text
        if open_begin is None:
            if _PEM_KEY_MARKER in group_text:
                open_begin = _find_open_pem_begin(pending)
        elif _PEM_END_MARKER in group_text and _PEM_KEY_MARKER in group_text:
            open_begin = _find_open_pem_begin(pending)
        cut = open_begin if open_begin is not None else _safe_flush_end(pending)
        if cut > 0:
            out.append(_scrub_piece(pending[:cut]))
            pacer.tick()
            pending = pending[cut:]
            if open_begin is not None:
                open_begin -= cut
    if pending:
        out.append(_scrub_piece(pending))
        pacer.tick()
    return "".join(out)


# --- Tokens (high-entropy near trigger keywords) --------------------

# token=..., api_key=..., apikey=..., or "Bearer XYZ" — high-entropy [A-Za-z0-9_-]{32,}.
_TOKEN_KV = re.compile(
    r"\b(token|api[_-]?key|apikey)\s*[=:]\s*[A-Za-z0-9_\-]{32,}",
    re.IGNORECASE,
)
_BEARER_TOKEN = re.compile(r"\bBearer\s+[A-Za-z0-9_\-]{32,}")


def redact_tokens(text: str) -> str:
    """Redact high-entropy tokens near token=/api_key=/Bearer keywords."""
    if not text:
        return ""

    def _kv(match: re.Match[str]) -> str:
        return f"{match.group(1)}=<REDACTED>"

    text = _TOKEN_KV.sub(_kv, text)
    text = _BEARER_TOKEN.sub("Bearer <REDACTED>", text)
    return text


# --- Hostnames ------------------------------------------------------

# DNS-style names: 1+ labels of ASCII alnum/hyphen joined by dots, ending in
# a 2–63-letter "TLD". ``localhost`` is preserved (not PII, useful for triage).
#
# WARNING: this matcher is intentionally narrow but still over-eager — it
# matches ``radio.json``, ``audio.log``, ``script.py``, etc. Apply ONLY at
# call sites where the value is known to be a hostname (e.g. the radio's
# ``host`` connection field). Do NOT add to a generic ``_redact`` chain.
_HOSTNAME = re.compile(
    r"\b(?!localhost\b)"
    r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
    r"[a-zA-Z]{2,63}\b"
)


def redact_hostnames(text: str) -> str:
    """Replace DNS-shape hostnames with ``<HOSTNAME>``.

    Preserves ``localhost`` and bare hostnames without a TLD (e.g. ``IC-7610``).

    .. warning::

       This redactor will scrub anything matching ``label.tld`` shape, including
       filenames like ``radio.json`` and ``script.py``. Apply only to fields
       known to carry hostnames. See the ``_redact_host`` helper in
       :mod:`rigplane.diagnostics.contributors.radio` for the safe call site.
    """
    if not text:
        return ""
    return _HOSTNAME.sub("<HOSTNAME>", text)


# --- Yield pacing ---------------------------------------------------
# Scrubbing runs in a worker thread of the radio process; a long regex holds
# the GIL and stalls the asyncio loop, so scrub work yields the GIL regularly.
# Budgets tuned with a real Core process and a CAT client (MOR-7232).
SCRUB_WORK_BUDGET_S = 0.005  # hand the GIL back after about this much work
SCRUB_YIELD_PAUSE_S = 0.001  # this long; sleep(0) would not hand the GIL over


class YieldPacer:
    """Yield the interpreter after bursts of scrub work.

    Call :meth:`tick` between small portions of work (pieces, files). Once
    more than ``SCRUB_WORK_BUDGET_S`` has elapsed since the previous yield,
    it sleeps ``SCRUB_YIELD_PAUSE_S`` (which releases the GIL, unlike a
    zero sleep) and restarts the budget.
    """

    def __init__(self) -> None:
        self._slice_start = monotonic()

    def tick(self) -> None:
        now = monotonic()
        if now - self._slice_start >= SCRUB_WORK_BUDGET_S:
            sleep(SCRUB_YIELD_PAUSE_S)
            self._slice_start = monotonic()


# --- Catalogue ------------------------------------------------------

REDACTORS: tuple[str, ...] = ("paths", "ips", "credentials", "tokens")
"""Names of the scrubbers run on a bundle, recorded in
``manifest.redactions_applied``.

``hostnames`` is intentionally NOT in this catalogue: :func:`redact_hostnames`
is opt-in per call-site (currently only the radio host field) because the
``label.tld`` shape over-matches generic identifiers like ``radio.json``."""
