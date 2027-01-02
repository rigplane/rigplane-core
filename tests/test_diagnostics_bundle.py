"""Tests for ``rigplane.diagnostics.bundle.build_bundle``."""

from __future__ import annotations

import json
import os
import tempfile
import zipfile
from pathlib import Path
from unittest import mock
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
from rigplane.diagnostics.contributors.logs import LogsContributor
from test_diagnostics_redaction import _filler_line, _whole_text_scrub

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
# Piecewise scrubbing is byte-identical to the whole-text level-2 scrub
# ``redact_tokens(redact_credentials(text))``; at zip time every member is
# scrubbed again except ones byte-identical to bytes already scrubbed (matched
# by content digest, never by mtime/size). All secrets in fixtures are
# obviously fake; documentation IPs (TEST-NET) stand in for public ones.


def _contribute_log(log_bytes: bytes, tmp_path: Path) -> Path:
    """Run the line-pass log contribution; return the staged log path."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "rigplane.log").write_bytes(log_bytes)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    LogsContributor().contribute(_make_ctx(log_dir=log_dir), out_dir)
    return out_dir / "rigplane.log"


class _JsonSecretsContributor:
    name = "jsonsecrets"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        # Not JSON yet: "\\q" is a bad escape. The first scrub replaces it, which
        # makes the text valid JSON; only the scrub at zip time sees the key.
        (output_dir / "data.json").write_text(
            '{"password":"FAKE123","note":"password=bad\\q "}',
            encoding="utf-8",
        )


def test_json_member_secrets_absent_from_zip(tmp_path: Path) -> None:
    """A member the first scrub turned into JSON is scrubbed again at zip time."""
    register(_JsonSecretsContributor)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(), out)

    with zipfile.ZipFile(out) as zf:
        member = zf.read("jsonsecrets/data.json")

    assert b"FAKE123" not in member
    assert b"bad" not in member


_BENIGN_NOTES = "status: all systems nominal\n"
_SECRET_NOTES = "password = FAKETEST-REPL-01\n"


class _EarlyContributor:
    name = "early"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "notes.txt").write_text(_BENIGN_NOTES, encoding="utf-8")


class _LateContributor:
    name = "late"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        # Replace the earlier member with secret bytes of equal length and
        # restore the mtime: under an mtime/size skip this would reach the zip
        # unscrubbed, but the content digest no longer matches.
        target = output_dir.parent / "early" / "notes.txt"
        before = target.stat()
        target.write_bytes(_SECRET_NOTES.encode("utf-8"))
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))


def test_replaced_member_is_scrubbed_despite_restored_mtime(tmp_path: Path) -> None:
    """Equal length plus restored mtime must not skip the zip-time scrub."""
    assert len(_SECRET_NOTES.encode("utf-8")) == len(_BENIGN_NOTES.encode("utf-8"))
    register(_EarlyContributor)
    register(_LateContributor)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(), out)

    with zipfile.ZipFile(out) as zf:
        member = zf.read("early/notes.txt")

    assert b"FAKETEST-REPL-01" not in member
    assert b"<REDACTED>" in member


class _BenignContributor:
    name = "benign"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "notes.txt").write_text(_BENIGN_NOTES, encoding="utf-8")


def test_unchanged_member_is_not_rescrubbed_in_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member the first scrub left byte-identical is zipped as-is."""
    calls: list[bytes] = []
    real_scrub = _bundle_module._scrub_member_data

    def _recording_scrub(data: bytes, pacer: object = None) -> bytes:
        calls.append(data)
        return real_scrub(data, pacer)  # type: ignore[arg-type]

    monkeypatch.setattr(_bundle_module, "_scrub_member_data", _recording_scrub)
    register(_BenignContributor)
    build_bundle(_make_ctx(), tmp_path / "report.zip")

    # Once after the contributor ran; the zip pass must not scrub it again.
    assert calls.count(_BENIGN_NOTES.encode("utf-8")) == 1


class _BinaryContributor:
    name = "binary"

    def contribute(self, ctx: BundleContext, output_dir: Path) -> None:
        (output_dir / "nul.bin").write_bytes(b"abc\x00def\x01\x02")
        (output_dir / "raw.bin").write_bytes(b"\xff\xfe\x00raw")


def test_binary_members_pass_through_byte_identical(tmp_path: Path) -> None:
    """NUL bytes and undecodable bytes are preserved, never scrubbed."""
    register(_BinaryContributor)
    out = tmp_path / "report.zip"
    build_bundle(_make_ctx(), out)

    with zipfile.ZipFile(out) as zf:
        assert zf.read("binary/nul.bin") == b"abc\x00def\x01\x02"
        assert zf.read("binary/raw.bin") == b"\xff\xfe\x00raw"


def test_bundle_paces_both_scrub_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large log yields the GIL in the contributor pass and the bundle scrub."""
    pauses: list[float] = []
    monkeypatch.setattr(
        _redaction_module, "sleep", lambda seconds: pauses.append(seconds)
    )
    slept_on: set[int] = set()
    real_tick = _redaction_module.YieldPacer.tick

    def _spy_tick(self: object) -> None:
        before = len(pauses)
        real_tick(self)  # type: ignore[arg-type]
        if len(pauses) > before:
            slept_on.add(id(self))

    monkeypatch.setattr(_redaction_module.YieldPacer, "tick", _spy_tick)
    sizes: list[int] = []
    real_piece = _redaction_module._scrub_piece

    def _recording_piece(text: str) -> str:
        sizes.append(len(text))
        return real_piece(text)

    monkeypatch.setattr(_redaction_module, "_scrub_piece", _recording_piece)

    register(LogsContributor)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log = (
        "-----BEGIN CERTIFICATE-----\n"
        + "".join(f"cert-body-line-{i}\n" for i in range(50))
        + "-----END CERTIFICATE-----\n"
        + "".join(_filler_line(i) for i in range(60000))
    )
    assert len(log.encode("utf-8")) > 2 * 1024 * 1024
    (log_dir / "rigplane.log").write_text(log, encoding="utf-8")
    build_bundle(_make_ctx(log_dir=log_dir), tmp_path / "report.zip")

    assert pauses
    assert all(p == _redaction_module.SCRUB_YIELD_PAUSE_S for p in pauses)
    # The line-pass pacer and the bundle-scrub pacer both yielded.
    assert len(slept_on) >= 2
    # No scrub call sees more than one piece of short lines.
    assert sizes
    assert max(sizes) <= _redaction_module._SCRUB_LINES_PER_PIECE * 100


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
    b"token:   \n",
    b"aws_secret_access_key =\n",
    b"FAKEAWSKEY-FUZZ-1234\n",
    b"set password\n",
    b"=\n",
    b"-----BEGIN PRIVATE KEY-----\n",
    b"FAKEPEM-BODY-FUZZ\n",
    b"-----END PRIVATE KEY-----\n",
    b"-----BEGIN CERTIFICATE-----\n",
    b"cert-body-fuzz\n",
    b"-----END CERTIFICATE-----\n",
    b"code_ABCDEFGHIJKLMNOPQRSTUVWXYZ\n",
    b"/Users/fakeuser/work 203.0.113.7\n",
    b"trailing spaces   \n",
    b"mixed\r\npassword = FAKETEST-PW-FUZZ-CRLF\r\n",
    b"B" * 300 + b"\n",
    b"line without final newline",
]


@given(
    payload=st.lists(st.sampled_from(_FUZZ_CHUNKS), min_size=1, max_size=40).map(
        b"".join
    )
)
@settings(max_examples=100, deadline=None)
def test_log_scrub_matches_whole_text_fuzz(payload: bytes) -> None:
    # Fresh dir per example: the function-scoped tmp_path fixture trips the
    # hypothesis health check, so it is not used here.
    # Short pieces put a border next to almost every chunk.
    with (
        tempfile.TemporaryDirectory() as work_name,
        mock.patch.object(_redaction_module, "_SCRUB_LINES_PER_PIECE", 3),
    ):
        work = Path(work_name)
        staged = _contribute_log(payload, work)
        assert _bundle_module._redacted_bytes(staged) == _whole_text_scrub(
            staged.read_text(encoding="utf-8")
        ).encode("utf-8")
