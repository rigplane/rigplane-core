"""Tests for ``rigplane.diagnostics.bundle.build_bundle``."""

from __future__ import annotations

import json
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from rigplane.diagnostics import (
    BundleContext,
    build_bundle,
    register,
)
from rigplane.diagnostics import _discovery
from rigplane.diagnostics import bundle as _bundle_module
from rigplane.diagnostics import redaction as _redaction_module
from rigplane.diagnostics._manifest import (
    SCHEMA_VERSION_V1,
    SCHEMA_VERSION_V2,
)
from rigplane.diagnostics.contributors import logs as _logs_module
from rigplane.diagnostics.contributors.logs import LogsContributor
from rigplane.diagnostics.redaction import (
    redact_credentials,
    redact_diagnostic_text,
    redact_ips,
    redact_paths,
    redact_tokens,
)

from hypothesis import given, settings
from hypothesis import strategies as st


@pytest.fixture(autouse=True)
def _isolate_contributors() -> Any:
    """Isolate bundle tests from runtime-registered AND built-in contributors."""
    _discovery._RUNTIME_REGISTERED.clear()
    saved_built_in = list(_discovery._BUILT_IN_CONTRIBUTORS)
    _discovery._BUILT_IN_CONTRIBUTORS.clear()
    yield
    _discovery._RUNTIME_REGISTERED.clear()
    _discovery._BUILT_IN_CONTRIBUTORS.clear()
    _discovery._BUILT_IN_CONTRIBUTORS.extend(saved_built_in)


def _make_ctx(**overrides: Any) -> BundleContext:
    base: dict[str, Any] = {
        "radio": None,
        "config_dir": Path("/tmp/cfg"),
        "log_dir": Path("/tmp/log"),
        "user_description": None,
        "issue_ref": None,
        "contact_email": None,
        "contact_callsign": None,
        "submission_id": "sub-123",
        "generated_at_unix": 1700000000,
    }
    base.update(overrides)
    return BundleContext(**base)


class _OkContributor:
    name = "ok"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "data.json").write_text("{}", encoding="utf-8")


class _OkContributor2:
    name = "ok2"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "info.txt").write_text("hello", encoding="utf-8")


class _AlphaContributor:
    name = "alpha"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "data.json").write_text("{}", encoding="utf-8")


class _FailingContributor:
    name = "fail"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        raise RuntimeError("boom")


class _FailingContributor2:
    name = "fail2"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        raise RuntimeError("kaput")


class _ValueErrorContributor:
    name = "verr"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        raise ValueError("kaboom")


class _RadioNoneAssertContributor:
    name = "radio-none"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        assert ctx.radio is None
        (output_dir / "ok.txt").write_text("ok", encoding="utf-8")


class _FlakyContributor:
    """Writes a file then raises — exercises partial-output cleanup."""

    name = "flaky"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "partial.txt").write_text("half-written", encoding="utf-8")
        raise RuntimeError("died after partial write")


def _read_manifest(zip_path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(zip_path) as zf:
        return json.loads(zf.read("manifest.json"))


def test_build_bundle_returns_existing_zip(tmp_path: Path) -> None:
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    assert result.exists()
    assert result == output_path.resolve()
    with zipfile.ZipFile(result) as zf:
        # If invalid, badzipfile would have raised on open
        assert "manifest.json" in zf.namelist()


def test_full_success_records_contributors(tmp_path: Path) -> None:
    register(_OkContributor)
    register(_OkContributor2)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)
    contributors = manifest.get("contributors", [])
    names = {c["name"] for c in contributors}
    assert {"ok", "ok2"}.issubset(names)
    assert "warnings" not in manifest


def test_partial_failure_records_warning(tmp_path: Path) -> None:
    register(_OkContributor)
    register(_FailingContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)
    contributor_names = {c["name"] for c in manifest.get("contributors", [])}
    assert "ok" in contributor_names

    warnings = manifest.get("warnings", [])
    matching = [w for w in warnings if w["contributor"] == "fail"]
    assert len(matching) == 1
    msg = matching[0]["message"]
    assert "RuntimeError" in msg
    assert "boom" in msg


def test_all_fail_still_produces_zip(tmp_path: Path) -> None:
    register(_FailingContributor)
    register(_FailingContributor2)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    assert result.exists()
    manifest = _read_manifest(result)
    warning_names = {w["contributor"] for w in manifest.get("warnings", [])}
    assert {"fail", "fail2"}.issubset(warning_names)

    contributor_names = {c["name"] for c in manifest.get("contributors", [])}
    assert "fail" not in contributor_names
    assert "fail2" not in contributor_names


def test_no_radio_does_not_break_assembly(tmp_path: Path) -> None:
    register(_RadioNoneAssertContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(radio=None), output_path)

    assert result.exists()
    manifest = _read_manifest(result)
    contributor_names = {c["name"] for c in manifest.get("contributors", [])}
    assert "radio-none" in contributor_names


def test_required_fields_present_no_nulls(tmp_path: Path) -> None:
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)

    assert manifest["schema_version"]
    assert manifest["submission_id"]
    assert manifest["generated_at_unix"]
    assert manifest["app"]["name"]
    assert manifest["app"]["version"]
    assert manifest["platform"]["os"]
    assert manifest["platform"]["arch"]

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for v in value.values():
                _walk(v)
        elif isinstance(value, list):
            for v in value:
                _walk(v)
        else:
            assert value is not None

    _walk(manifest)


def test_optional_fields_omitted_when_absent(tmp_path: Path) -> None:
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)
    assert "user_description" not in manifest
    assert "issue_ref" not in manifest
    assert "contact" not in manifest
    assert manifest["schema_version"] == "rigplane-bundle-v2"
    assert manifest["app"]["name"] == "rigplane"


def test_optional_fields_present_when_set(tmp_path: Path) -> None:
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(
        _make_ctx(
            user_description="hi",
            issue_ref="https://x",
            contact_email="a@b",
            contact_callsign="K1ABC",
        ),
        output_path,
    )

    manifest = _read_manifest(result)
    assert manifest["user_description"] == "hi"
    assert manifest["issue_ref"] == "https://x"
    assert manifest["contact"] == {"email": "a@b", "callsign": "K1ABC"}


def test_zip_layout_has_manifest_at_root_and_contributor_subdirs(
    tmp_path: Path,
) -> None:
    register(_AlphaContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    with zipfile.ZipFile(result) as zf:
        names = set(zf.namelist())

    assert "manifest.json" in names
    assert "alpha/data.json" in names


def test_record_warning_message_uses_repr(tmp_path: Path) -> None:
    register(_ValueErrorContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)
    warnings = manifest.get("warnings", [])
    assert warnings
    msg = warnings[0]["message"]
    assert "ValueError" in msg
    assert "kaboom" in msg


def test_partial_failure_cleans_up_partial_output(tmp_path: Path) -> None:
    """A contributor that writes files then raises must NOT leak those files into the zip.

    Regression for Codex review on PR #1408: previously, a per-contributor
    failure recorded a manifest warning but left the partial files in the
    staging directory, so they ended up in the bundle alongside the warning.
    """
    register(_FlakyContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)
    # Warning was recorded.
    warnings = manifest.get("warnings", [])
    matching = [w for w in warnings if w["contributor"] == "flaky"]
    assert len(matching) == 1
    # And NO partial file leaked into the zip.
    with zipfile.ZipFile(result) as zf:
        names = zf.namelist()
    assert not any(n.startswith("flaky/") for n in names), (
        f"partial files leaked: {names}"
    )


# ---------------------------------------------------------------------------
# Schema version selection (v1 / v2)
# ---------------------------------------------------------------------------


def test_default_schema_is_v2(tmp_path: Path) -> None:
    """rigplane v2.0.0+ emits rigplane-bundle-v2 by default."""
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path)

    manifest = _read_manifest(result)
    assert manifest["schema_version"] == "rigplane-bundle-v2"
    assert manifest["app"]["name"] == "rigplane"


def test_explicit_v2_schema(tmp_path: Path) -> None:
    """Passing schema_version=SCHEMA_VERSION_V2 yields the v2 wire shape."""
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path, schema_version=SCHEMA_VERSION_V2)

    manifest = _read_manifest(result)
    assert manifest["schema_version"] == "rigplane-bundle-v2"
    assert manifest["app"]["name"] == "rigplane"


def test_explicit_v1_schema_for_backwards_compat(tmp_path: Path) -> None:
    """Legacy icom-lan-bundle-v1 emission is preserved as an opt-in.

    Tower accepts both schemas during the deprecation window documented in
    docs/contracts/diagnostic-bundle-v2.md; this test exists so the v1 code
    path remains exercised.
    """
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    result = build_bundle(_make_ctx(), output_path, schema_version=SCHEMA_VERSION_V1)

    manifest = _read_manifest(result)
    assert manifest["schema_version"] == "icom-lan-bundle-v1"
    assert manifest["app"]["name"] == "icom-lan"


def test_unknown_schema_raises_value_error(tmp_path: Path) -> None:
    """Unsupported schema_version values are rejected with ValueError."""
    register(_OkContributor)
    output_path = tmp_path / "report.zip"
    with pytest.raises(ValueError, match="unsupported schema_version"):
        build_bundle(_make_ctx(), output_path, schema_version="rigplane-bundle-v999")


def test_app_name_is_locked_to_schema(tmp_path: Path) -> None:
    """schema_version drives app.name — caller cannot mismatch the two."""
    register(_OkContributor)

    out_v1 = tmp_path / "v1.zip"
    build_bundle(_make_ctx(), out_v1, schema_version=SCHEMA_VERSION_V1)
    out_v2 = tmp_path / "v2.zip"
    build_bundle(_make_ctx(), out_v2, schema_version=SCHEMA_VERSION_V2)

    m1 = _read_manifest(out_v1)
    m2 = _read_manifest(out_v2)
    assert (m1["schema_version"], m1["app"]["name"]) == (
        "icom-lan-bundle-v1",
        "icom-lan",
    )
    assert (m2["schema_version"], m2["app"]["name"]) == (
        "rigplane-bundle-v2",
        "rigplane",
    )


# ---------------------------------------------------------------------------
# MOR-7232: the bundle must not stall the radio (one bounded scrub pass)
# ---------------------------------------------------------------------------
#
# The oracle below is a frozen copy of the pre-MOR-7232 pipeline: a text-mode
# line pass for logs, then the shared whole-text scrub applied twice (once
# after each contributor, once while zipping). All secrets in fixtures are
# obviously fake; documentation IPs (TEST-NET) stand in for public ones.


def _oracle_redact_line(line: str) -> str:
    """Frozen copy of the old per-line log scrub."""
    return redact_credentials(redact_ips(redact_paths(line)))


def _oracle_redacted_bytes(data: bytes) -> bytes:
    """Frozen copy of the old shared whole-text scrub."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if "\x00" in text:
        return data
    return redact_diagnostic_text(text).encode("utf-8")


def _oracle_log_member_bytes(src_bytes: bytes, work_dir: Path) -> bytes:
    """Frozen copy of the old log pipeline: line pass, then two whole passes."""
    work_dir.mkdir(parents=True, exist_ok=True)
    src = work_dir / "oracle-src.log"
    mid = work_dir / "oracle-mid.log"
    src.write_bytes(src_bytes)
    with src.open("r", encoding="utf-8", errors="replace") as fin:
        with mid.open("w", encoding="utf-8") as fout:
            for line in fin:
                fout.write(_oracle_redact_line(line))
    return _oracle_redacted_bytes(_oracle_redacted_bytes(mid.read_bytes()))


def _oracle_generic_member_bytes(raw: bytes) -> bytes:
    """Frozen copy of the old pipeline for non-log members: two whole passes."""
    return _oracle_redacted_bytes(_oracle_redacted_bytes(raw))


def _bundle_log_member(log_bytes: bytes, tmp_path: Path) -> bytes:
    """Build a bundle with only the logs contributor and return the member."""
    register(LogsContributor)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "rigplane.log").write_bytes(log_bytes)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(log_dir=log_dir), out)
    with zipfile.ZipFile(out) as zf:
        return zf.read("logs/rigplane.log")


def _filler_line(i: int) -> str:
    """An ordinary log line: no trigger words, survives scrubbing unchanged."""
    return f"2026-05-03T12:00:{i % 60:02d}Z id={i} radio=IC-7300 ok\n"


def _log_with_secret(secret: list[str], at_line: int, total: int) -> bytes:
    lines = [_filler_line(i) for i in range(total)]
    lines[at_line:at_line] = secret
    return "".join(lines).encode("utf-8")


_PIECE = _redaction_module._SCRUB_LINES_PER_PIECE


@pytest.mark.parametrize(
    ("name", "secret", "at_line"),
    [
        ("password-split", ["login password =\n", "FAKETEST-PW-48213\n"], _PIECE - 1),
        (
            "bearer-split",
            ["Authorization: Bearer\n", "FAKETEST-Bearer-9xYzQwEr\n"],
            _PIECE - 1,
        ),
        ("token-split", ["api_key =\n", "F" * 32 + "-FAKE\n"], _PIECE - 1),
        (
            "aws-split",
            ["aws_secret_access_key =\n", "FAKEAWSKEY-1234567890abcdef\n"],
            _PIECE - 1,
        ),
        (
            "pem-straddling",
            [
                "-----BEGIN PRIVATE KEY-----\n",
                "FAKEPEM-BODY-12345\n",
                "-----END PRIVATE KEY-----\n",
            ],
            _PIECE - 2,
        ),
        (
            "pem-at-piece-start",
            [
                "-----BEGIN PRIVATE KEY-----\n",
                "FAKEPEM-BODY-67890\n",
                "-----END PRIVATE KEY-----\n",
            ],
            _PIECE,
        ),
        (
            "pem-unterminated",
            ["-----BEGIN PRIVATE KEY-----\n", "FAKEPEM-BODY-NOEND-12345\n"],
            _PIECE - 1,
        ),
        (
            "token-blank-gap",
            ["token =\n", "\n", "\n", "\n", "\n", "G" * 32 + "-FAKE\n"],
            _PIECE - 1,
        ),
        (
            "password-key-sep-value-split",
            ["set password\n", "=\n", "FAKETEST-PW-WEIRD\n"],
            _PIECE - 2,
        ),
        (
            "activation-at-boundary",
            ["license code_ABCDEFGHIJKLMNOPQRSTUVWXYZ done\n"],
            _PIECE - 1,
        ),
        (
            "lowercase-bearer-token",
            ["Bearer " + "H" * 40 + "-FAKE\n"],
            _PIECE - 1,
        ),
        (
            "mixed-line",
            ["/Users/fakeuser/work password = FAKETEST-PW-MIX 203.0.113.7\n"],
            _PIECE - 1,
        ),
    ],
)
def test_log_member_matches_oracle_straddling(
    tmp_path: Path, name: str, secret: list[str], at_line: int
) -> None:
    """Secrets straddling a piece boundary scrub exactly like the old pipeline."""
    del name
    log_bytes = _log_with_secret(secret, at_line, _PIECE + 10)
    assert _bundle_log_member(log_bytes, tmp_path) == _oracle_log_member_bytes(
        log_bytes, tmp_path / "oracle"
    )


def test_log_long_line_matches_oracle(tmp_path: Path) -> None:
    """A single unsplittable very long line with a secret matches the oracle."""
    log_bytes = _log_with_secret(
        ["x" * 30000 + " password = FAKETEST-PW-LONG " + "y" * 30000 + "\n"],
        _PIECE - 1,
        _PIECE + 2,
    )
    assert _bundle_log_member(log_bytes, tmp_path) == _oracle_log_member_bytes(
        log_bytes, tmp_path / "oracle"
    )


@pytest.mark.parametrize(
    ("name", "log_bytes"),
    [
        ("crlf", b"a=1\r\npassword = FAKETEST-PW-CRLF\r\nok\r\n"),
        ("crlf-split", b"a=1\r\ntoken =\r\n" + b"F" * 32 + b"\r\nok\r\n"),
        ("lone-cr", b"a=1\rpassword = FAKETEST-PW-CR\r\nok\r\n"),
        ("nul", b"abc\x00def password = FAKETEST-PW-NUL\n"),
        ("invalid-utf8", b"start \xff\xfe middle password = FAKETEST-PW-BIN\nend\n"),
        ("no-final-newline", b"a=1\npassword = FAKETEST-PW-NONL"),
        ("empty", b""),
        ("tiny", b"password =\nFAKETEST-PW-TINY\n"),
        ("long-encoded-line", b"a=1\n" + b"A" * 250 + b"\n"),
        ("whole-file-long-encoded", b"B" * 250),
        ("single-line-json", b'{"password": "FAKEJSONPW-1", "freq_hz": 14250000}\n'),
        (
            "pretty-json",
            b'{\n  "token": "FAKEJSONTOKEN-2",\n  "nested": {"secret": "x"}\n}\n',
        ),
    ],
)
def test_log_member_matches_oracle_special(
    tmp_path: Path, name: str, log_bytes: bytes
) -> None:
    """CRLF, NUL, binary, JSON, unterminated and degenerate logs match the oracle."""
    del name
    assert _bundle_log_member(log_bytes, tmp_path) == _oracle_log_member_bytes(
        log_bytes, tmp_path / "oracle"
    )


def test_log_many_secrets_match_oracle(tmp_path: Path) -> None:
    """Several shapes in one file, at two different piece boundaries."""
    secret: list[str] = [
        "login password =\n",
        "FAKETEST-PW-MULTI-1\n",
        "-----BEGIN PRIVATE KEY-----\n",
        "FAKEPEM-BODY-MULTI\n",
        "-----END PRIVATE KEY-----\n",
        "token =\n",
        "J" * 32 + "\n",
        "code_ABCDEFGHIJKLMNOPQRSTUVWXYZ\n",
        "Bearer FAKETEST-Bearer-MULTI-9xYz\n",
    ]
    lines = [_filler_line(i) for i in range(2 * _PIECE + 10)]
    lines[_PIECE - 1 : _PIECE - 1] = secret[:2]
    lines[2 * _PIECE - 3 : 2 * _PIECE - 3] = secret[2:]
    log_bytes = "".join(lines).encode("utf-8")
    assert _bundle_log_member(log_bytes, tmp_path) == _oracle_log_member_bytes(
        log_bytes, tmp_path / "oracle"
    )


class _JsonContributor:
    name = "json3"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "data.json").write_text(
            '{\n  "password": "FAKEJSONPW-3",\n  "nested": {"token": "x"},\n  "ok": 1\n}\n',
            encoding="utf-8",
        )


class _TextContributor:
    name = "text3"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "notes.txt").write_text(
            "note password =\nFAKETEST-TP-1\nBearer FAKETEST-TP-Bearer\n",
            encoding="utf-8",
        )


def test_generic_members_match_oracle(tmp_path: Path) -> None:
    """Non-log members keep byte-identical output although zipped only once."""
    register(_JsonContributor)
    register(_TextContributor)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(), out)

    with zipfile.ZipFile(out) as zf:
        zipped_json = zf.read("json3/data.json")
        zipped_text = zf.read("text3/notes.txt")

    assert zipped_json == _oracle_generic_member_bytes(
        b'{\n  "password": "FAKEJSONPW-3",\n  "nested": {"token": "x"},\n  "ok": 1\n}\n'
    )
    assert zipped_text == _oracle_generic_member_bytes(
        b"note password =\nFAKETEST-TP-1\nBearer FAKETEST-TP-Bearer\n"
    )
    assert b"FAKETEST-TP-1" not in zipped_text
    assert b"FAKEJSONPW-3" not in zipped_json


# No scrub call may see a whole large file for an ordinary multi-MiB log:
# the contributor line pass runs per line and the bundle scrub runs in
# bounded pieces; the zip pass skips unchanged members instead of rescanning.
_MAX_SCRUB_ARG_BYTES = 65536


def _record_scrub_sizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the input size of every per-line and per-piece scrub call."""
    sizes: list[int] = []
    real_piece = _redaction_module._scrub_piece
    real_line = _logs_module.redact_credentials

    def _recording_piece(text: str) -> str:
        sizes.append(len(text))
        return real_piece(text)

    def _recording_line(text: str) -> str:
        sizes.append(len(text))
        return real_line(text)

    monkeypatch.setattr(_redaction_module, "_scrub_piece", _recording_piece)
    monkeypatch.setattr(_logs_module, "redact_credentials", _recording_line)
    return sizes


def test_large_log_never_sees_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sizes = _record_scrub_sizes(monkeypatch)
    log_bytes = "".join(_filler_line(i) for i in range(50000)).encode("utf-8")
    assert len(log_bytes) > 2 * 1024 * 1024
    member = _bundle_log_member(log_bytes, tmp_path)
    assert sizes
    assert max(sizes) <= _MAX_SCRUB_ARG_BYTES
    # Ordinary filler lines are inert: the passes leave them byte-identical.
    assert member == log_bytes


def test_large_log_with_early_certificate_stays_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CERTIFICATE block never holds the rest: no call sees the whole file."""
    sizes = _record_scrub_sizes(monkeypatch)
    cert = (
        "-----BEGIN CERTIFICATE-----\n"
        + "".join(f"cert-body-line-{i}\n" for i in range(50))
        + "-----END CERTIFICATE-----\n"
    )
    log_bytes = (cert + "".join(_filler_line(i) for i in range(50000))).encode()
    assert len(log_bytes) > 2 * 1024 * 1024
    member = _bundle_log_member(log_bytes, tmp_path)
    assert sizes
    assert max(sizes) <= _MAX_SCRUB_ARG_BYTES
    assert member == _oracle_log_member_bytes(log_bytes, tmp_path / "oracle")


def test_piece_encoded_run_is_not_redacted_as_whole_value(tmp_path: Path) -> None:
    """A piece that is one long encoded run must not trigger the encoded rule.

    The unterminated private-key header cuts the first piece right after the
    run; the whole member is not one encoded run, so the run must survive —
    exactly like the whole-text scrub.
    """
    run = "A" * 250
    text = run + "-----BEGIN PRIVATE KEY-----\nFAKEPEM-NOEND\ntail line\n"
    raw = text.encode("utf-8")
    member_file = tmp_path / "member.txt"
    member_file.write_bytes(raw)
    member = _bundle_module._redacted_bytes(member_file)
    assert member == redact_tokens(redact_credentials(text)).encode("utf-8")
    assert run.encode("utf-8") in member


def test_bundle_scrubs_each_member_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    real_redacted_bytes = _bundle_module._redacted_bytes

    def _recording_redacted_bytes(path: Path, pacer: object = None) -> bytes:
        seen.append(path.name)
        return real_redacted_bytes(path, pacer)  # type: ignore[arg-type]

    monkeypatch.setattr(_bundle_module, "_redacted_bytes", _recording_redacted_bytes)
    register(LogsContributor)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "rigplane.log").write_text("a=1\n", encoding="utf-8")
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(log_dir=log_dir), out)

    # The contributor loop scrubs the log once; the zip pass skips it unchanged.
    assert seen.count("rigplane.log") == 1
    # The manifest is written after the loop, so it still goes through scrub.
    assert seen.count("manifest.json") == 1


class _LeakyThirdParty:
    name = "thirdparty"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "notes.txt").write_text(
            "password = FAKETEST-TP-2\nBearer FAKETEST-TP-TOKEN-9xYzQwEr\n",
            encoding="utf-8",
        )


def test_runtime_contributor_file_scrubbed_in_zip(tmp_path: Path) -> None:
    register(_LeakyThirdParty)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(), out)

    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert "thirdparty/notes.txt" in names
        member = zf.read("thirdparty/notes.txt")
        manifest = _read_manifest(out)

    assert b"FAKETEST-TP-2" not in member
    assert b"FAKETEST-TP-TOKEN-9xYzQwEr" not in member
    assert b"<REDACTED>" in member
    entry = next(c for c in manifest["contributors"] if c["name"] == "thirdparty")
    assert entry["size_bytes"] == len(member)


class _PrescrubbedClaimant:
    name = "claimedprescrubbed"

    # Ignored: the bundle scrubs every member through its own scrub, so a
    # contributor cannot switch scrubbing off (by accident or by subclassing).
    outputs_prescrubbed = True

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "notes.txt").write_text(
            "password = FAKETEST-TP-PRESCRUBBED\\n",
            encoding="utf-8",
        )


def test_prescrubbed_claimant_still_scrubbed(tmp_path: Path) -> None:
    register(_PrescrubbedClaimant)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(), out)

    with zipfile.ZipFile(out) as zf:
        member = zf.read("claimedprescrubbed/notes.txt")

    assert b"FAKETEST-TP-PRESCRUBBED" not in member
    assert b"<REDACTED>" in member


def test_worker_yields_while_scrubbing_large_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []
    monkeypatch.setattr(
        _redaction_module, "sleep", lambda seconds: pauses.append(seconds)
    )
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "rigplane.log").write_bytes(
        "".join(_filler_line(i) for i in range(20000)).encode("utf-8")
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    LogsContributor().contribute(_make_ctx(log_dir=log_dir), out_dir)

    assert pauses
    assert all(p == _redaction_module.SCRUB_YIELD_PAUSE_S for p in pauses)


_FUZZ_CHUNKS = [
    b"2026-05-03T12:00:00Z id=1 radio=IC-7300 ok\n",
    b"2026-05-03T12:00:01Z id=2 radio=IC-7300 ok\n",
    b"login password =\n",
    b"FAKETEST-PW-FUZZ-48213\n",
    b"password = FAKETEST-PW-FUZZ-SAME\n",
    b"Authorization: Bearer\n",
    b"FAKETEST-Bearer-FUZZ-9xYz\n",
    b"api_key =\n",
    b"FAKETEST-FUZZ-0123456789abcdef0123\n",
    b"token =\n",
    b"\n",
    b"\n\n",
    b"aws_secret_access_key =\n",
    b"FAKEAWSKEY-FUZZ-1234\n",
    b"-----BEGIN PRIVATE KEY-----\n",
    b"FAKEPEM-BODY-FUZZ\n",
    b"-----END PRIVATE KEY-----\n",
    b"-----BEGIN PRIVATE KEY-----\n",
    b"code_ABCDEFGHIJKLMNOPQRSTUVWXYZ\n",
    b"/Users/fakeuser/work 203.0.113.7\n",
    b'{"password": "FAKEJSONPW-FUZZ"}\n',
    b"line without newline end",
    b"trailing spaces   \n",
    b"\r\n",
    b"mixed\r\npassword = FAKETEST-PW-FUZZ-CRLF\r\n",
    b"\x00",
    b"\xff\xfe",
    b"A" * 3000 + b"\n",
    b"set password\n",
    b"=\n",
]


@given(
    payload=st.lists(st.sampled_from(_FUZZ_CHUNKS), min_size=1, max_size=40).map(
        b"".join
    )
)
@settings(max_examples=100, deadline=None)
def test_log_scrub_matches_oracle_fuzz(payload: bytes) -> None:
    # Fresh dir per example: the function-scoped tmp_path fixture trips the
    # hypothesis health check, so it is not used here.
    with tempfile.TemporaryDirectory() as work_name:
        work = Path(work_name)
        log_dir = work / "logs"
        log_dir.mkdir()
        (log_dir / "rigplane.log").write_bytes(payload)
        out_dir = work / "out"
        out_dir.mkdir()
        LogsContributor().contribute(_make_ctx(log_dir=log_dir), out_dir)
        member = _bundle_module._redacted_bytes(out_dir / "rigplane.log")
        assert member == _oracle_log_member_bytes(payload, work / "oracle")
