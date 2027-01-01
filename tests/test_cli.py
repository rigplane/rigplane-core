"""Tests for CLI module — parser, frequency parsing, main entry."""

import argparse
import io
import logging
import signal
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import platformdirs
import pytest

from rigplane import cli
from rigplane.cli import (
    _HOST_NOT_SET,
    _ShutdownBackstop,
    _build_backend_config,
    _build_parser,
    _finalize_ptt_args,
    _parse_frequency,
    _resolve_password,
    check_ports_available,
    main,
)
from rigplane.backends.config import (
    LanBackendConfig,
    RigctldBackendConfig,
    SerialBackendConfig,
    YaesuCatBackendConfig,
)
from rigplane.core.radio_protocol import RadioIdentity, RadioIdentityStatus
from rigplane.runtime.managed_tx_authority import ManagedTxProjection, ShutdownResult
from rigplane.runtime.managed_tx_composition import ManagedTxComposition
from rigplane.runtime.managed_tx_state import (
    ActuationDiagnostic,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxEffect,
    ManagedTxIntent,
    ManagedTxState,
    ReleasePlan,
)
from rigplane.sdr import soapy_source
from rigplane.testing.timing import VirtualClock, await_until


def test_discovery_flag_is_the_public_contract_with_rigplane_pro():
    # Pro forwards this exact argument; renaming it must be a deliberate, visible change.
    assert cli.INTERNAL_SOAPY_DISCOVERY_FLAG == "--internal-soapy-discovery"
    assert "INTERNAL_SOAPY_DISCOVERY_FLAG" in cli.__all__


def test_internal_soapy_discovery_runs_before_parser(monkeypatch):
    calls = []

    def run_discovery():
        calls.append("discovery")

    monkeypatch.setattr(sys, "argv", ["rigplane", "--internal-soapy-discovery"])
    monkeypatch.setattr(soapy_source, "_discovery_main", run_discovery)
    monkeypatch.setattr(
        cli, "_build_parser", lambda: pytest.fail("built normal parser")
    )

    assert main() is None
    assert calls == ["discovery"]


def test_normal_main_argv_reaches_parser(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["rigplane", "--version"])
    monkeypatch.setattr(
        soapy_source, "_discovery_main", lambda: pytest.fail("ran discovery helper")
    )

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 0
    assert capsys.readouterr().out.startswith("rigplane ")


class TestParseFrequency:
    def test_hz(self):
        assert _parse_frequency("14074000") == 14_074_000

    def test_khz(self):
        assert _parse_frequency("14074k") == 14_074_000

    def test_khz_suffix(self):
        assert _parse_frequency("14074khz") == 14_074_000

    def test_mhz(self):
        assert _parse_frequency("14.074m") == 14_074_000

    def test_mhz_suffix(self):
        assert _parse_frequency("14.074mhz") == 14_074_000

    def test_float_hz(self):
        assert _parse_frequency("7074000.0") == 7_074_000

    def test_whitespace(self):
        assert _parse_frequency("  14074000  ") == 14_074_000


class TestBuildParser:
    def test_parser_created(self):
        p = _build_parser()
        assert isinstance(p, argparse.ArgumentParser)

    def test_status_command(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.command == "status"

    def test_freq_get(self):
        p = _build_parser()
        args = p.parse_args(["freq"])
        assert args.command == "freq"
        assert args.value is None

    def test_freq_set(self):
        p = _build_parser()
        args = p.parse_args(["freq", "14074000"])
        assert args.command == "freq"
        assert args.value == "14074000"

    def test_mode_get(self):
        p = _build_parser()
        args = p.parse_args(["mode"])
        assert args.command == "mode"
        assert args.value is None

    def test_mode_set(self):
        p = _build_parser()
        args = p.parse_args(["mode", "USB"])
        assert args.command == "mode"
        assert args.value == "USB"

    def test_power_get(self):
        p = _build_parser()
        args = p.parse_args(["power"])
        assert args.command == "power"
        assert args.value is None

    def test_power_set(self):
        p = _build_parser()
        args = p.parse_args(["power", "100"])
        assert args.command == "power"
        assert args.value == 100

    def test_meter(self):
        p = _build_parser()
        args = p.parse_args(["meter"])
        assert args.command == "meter"

    def test_audio_caps(self):
        p = _build_parser()
        args = p.parse_args(["audio", "caps"])
        assert args.command == "audio"
        assert args.audio_command == "caps"

    def test_audio_caps_json(self):
        p = _build_parser()
        args = p.parse_args(["audio", "caps", "--json"])
        assert args.command == "audio"
        assert args.audio_command == "caps"
        assert args.json is True

    def test_audio_caps_stats(self):
        p = _build_parser()
        args = p.parse_args(["audio", "caps", "--stats"])
        assert args.command == "audio"
        assert args.audio_command == "caps"
        assert args.stats is True

    def test_audio_rx(self):
        p = _build_parser()
        args = p.parse_args(["audio", "rx", "--out", "rx.wav", "--seconds", "10"])
        assert args.command == "audio"
        assert args.audio_command == "rx"
        assert args.output_file == "rx.wav"
        assert args.seconds == 10.0

    def test_audio_rx_common_flags(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "audio",
                "rx",
                "--out",
                "rx.wav",
                "--sample-rate",
                "24000",
                "--channels",
                "2",
                "--json",
                "--stats",
            ]
        )
        assert args.sample_rate == 24000
        assert args.channels == 2
        assert args.json is True
        assert args.stats is True

    def test_audio_tx(self):
        p = _build_parser()
        args = p.parse_args(["audio", "tx", "--in", "tx.wav"])
        assert args.command == "audio"
        assert args.audio_command == "tx"
        assert args.input_file == "tx.wav"

    def test_audio_loopback(self):
        p = _build_parser()
        args = p.parse_args(["audio", "loopback", "--seconds", "3"])
        assert args.command == "audio"
        assert args.audio_command == "loopback"
        assert args.seconds == 3.0

    def test_audio_probe(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "audio",
                "probe",
                "--dry-run",
                "--json",
                "--output",
                "probe.json",
                "--duration",
                "0.25",
                "--limit",
                "4",
                "--candidate-cooldown",
                "35",
                "--retry-rejected",
                "1",
            ]
        )
        assert args.command == "audio"
        assert args.audio_command == "probe"
        assert args.dry_run is True
        assert args.json is True
        assert args.output == "probe.json"
        assert args.duration == 0.25
        assert args.limit == 4
        assert args.candidate_cooldown == 35.0
        assert args.retry_rejected == 1

    def test_ptt_on(self):
        p = _build_parser()
        args = p.parse_args(["ptt", "on"])
        assert args.command == "ptt"
        assert args.state == "on"

    def test_ptt_off(self):
        p = _build_parser()
        args = p.parse_args(["ptt", "off"])
        assert args.state == "off"

    def test_ptt_for_implies_on(self):
        # ``rigplane ptt --for 5`` is the shape the operator reaches for; the
        # positional stays available so ``ptt on --for 5`` means the same.
        p = _build_parser()
        for argv in (["ptt", "--for", "5"], ["ptt", "on", "--for", "5"]):
            args = p.parse_args(argv)
            _finalize_ptt_args(p, args)
            assert (args.state, args.hold_seconds) == ("on", 5.0)

    def test_ptt_on_without_for_holds_indefinitely(self):
        p = _build_parser()
        args = p.parse_args(["ptt", "on"])
        _finalize_ptt_args(p, args)
        assert (args.state, args.hold_seconds) == ("on", None)

    @pytest.mark.parametrize(
        "argv",
        [
            ["ptt"],  # bare ``ptt`` must not key the rig by accident
            ["ptt", "--for", "0"],  # a 0 s key is a hot-switch transient
            ["ptt", "--for", "-1"],
            ["ptt", "--for", "inf"],  # a bounded flag that never ends
            ["ptt", "--for", "nan"],
            ["ptt", "--for", "soon"],
            # ``ptt off`` is the recovery path for a rig another build left
            # keyed; a duration on it is meaningless, so reject it explicitly.
            ["ptt", "off", "--for", "5"],
        ],
    )
    def test_ptt_rejects_unusable_argv(self, argv):
        p = _build_parser()
        with pytest.raises(SystemExit) as exc:
            _finalize_ptt_args(p, p.parse_args(argv))
        assert exc.value.code == 2

    def test_cw(self):
        p = _build_parser()
        args = p.parse_args(["cw", "CQ CQ DE KN4KYD"])
        assert args.command == "cw"
        assert args.text == "CQ CQ DE KN4KYD"

    def test_power_on(self):
        p = _build_parser()
        args = p.parse_args(["power-on"])
        assert args.command == "power-on"

    def test_power_off(self):
        p = _build_parser()
        args = p.parse_args(["power-off"])
        assert args.command == "power-off"

    def test_discover(self):
        p = _build_parser()
        args = p.parse_args(["discover"])
        assert args.command == "discover"

    def test_discover_serial_alias_and_hamlib_flags(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "discover",
                "--serial",
                "--hamlib-candidates",
                "--hamlib-validate",
                "--rigctld-host",
                "radio.local",
                "--rigctld-port",
                "4533",
                "--hamlib-model-id",
                "3073",
            ]
        )
        assert args.serial_only is True
        assert args.hamlib_candidates is True
        assert args.hamlib_validate is True
        assert args.rigctld_host == "radio.local"
        assert args.rigctld_port == 4533
        assert args.hamlib_model_id == 3073

    def test_discover_lan_and_serial_filters_are_mutually_exclusive(self):
        p = _build_parser()
        with pytest.raises(SystemExit):
            p.parse_args(["discover", "--serial", "--lan-only"])

    def test_json_flag(self):
        p = _build_parser()
        args = p.parse_args(["status", "--json"])
        assert args.json is True

    def test_control_port_default(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.control_port == 50001

    def test_control_port_override(self):
        p = _build_parser()
        args = p.parse_args(["--control-port", "50002", "status"])
        assert args.control_port == 50002

    def test_deprecated_port_sets_control_port(self):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args(["--port", "9999", "status"])
        assert args.control_port == 9999
        assert "deprecated" in mock_stderr.getvalue().lower()


class TestPasswordResolution:
    """Verify password resolution: --pass (deprecated) > --pass-file > $ICOM_PASS."""

    def test_env_var_used_when_no_cli_flags(self, monkeypatch):
        monkeypatch.setenv("ICOM_PASS", "env-secret")
        p = _build_parser()
        args = p.parse_args(["status"])
        assert _resolve_password(args) == "env-secret"

    def test_empty_when_nothing_set(self, monkeypatch):
        monkeypatch.delenv("ICOM_PASS", raising=False)
        p = _build_parser()
        args = p.parse_args(["status"])
        assert _resolve_password(args) == ""

    def test_pass_file_overrides_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ICOM_PASS", "env-secret")
        pw_file = tmp_path / "pw.txt"
        pw_file.write_text("file-secret\n", encoding="utf-8")
        p = _build_parser()
        args = p.parse_args(["--pass-file", str(pw_file), "status"])
        assert _resolve_password(args) == "file-secret"

    def test_cli_pass_overrides_pass_file_and_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ICOM_PASS", "env-secret")
        pw_file = tmp_path / "pw.txt"
        pw_file.write_text("file-secret", encoding="utf-8")
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO):
            args = p.parse_args(
                ["--pass", "cli-secret", "--pass-file", str(pw_file), "status"]
            )
        assert _resolve_password(args) == "cli-secret"

    def test_deprecation_warning_on_cli_pass(self, monkeypatch):
        monkeypatch.delenv("ICOM_PASS", raising=False)
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            p.parse_args(["--pass", "secret", "status"])
        err = mock_stderr.getvalue()
        assert "DeprecationWarning" in err
        assert "--pass" in err
        assert "ICOM_PASS" in err

    def test_password_alias_matches_user_expectation(self, monkeypatch):
        monkeypatch.delenv("ICOM_PASS", raising=False)
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args(["--password", "cli-secret", "status"])
        assert _resolve_password(args) == "cli-secret"
        assert "--password" in mock_stderr.getvalue()

    def test_no_warning_without_cli_pass(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ICOM_PASS", "env-secret")
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            p.parse_args(["status"])
        assert "DeprecationWarning" not in mock_stderr.getvalue()

    def test_pass_file_missing_exits(self, tmp_path):
        p = _build_parser()
        args = p.parse_args(["--pass-file", str(tmp_path / "nope.txt"), "status"])
        with patch("sys.stderr", new_callable=io.StringIO):
            with pytest.raises(SystemExit):
                _resolve_password(args)

    def test_cli_pass_empty_string_overrides_env(self, monkeypatch):
        """--pass '' (explicit empty string) must win over $ICOM_PASS (#984)."""
        monkeypatch.setenv("ICOM_PASS", "env-secret")
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO):
            args = p.parse_args(["--pass", "", "status"])
        assert _resolve_password(args) == ""

    def test_pass_file_first_line_only(self, tmp_path):
        """--pass-file returns only the first line, ignoring trailing content (#985)."""
        pw_file = tmp_path / "pw.txt"
        pw_file.write_text("real-secret\n# comment\nextra-line\n", encoding="utf-8")
        p = _build_parser()
        args = p.parse_args(["--pass-file", str(pw_file), "status"])
        assert _resolve_password(args) == "real-secret"

    def test_deprecated_port_prints_warning(self):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            p.parse_args(["--port", "9999", "status"])
        assert "--control-port" in mock_stderr.getvalue()

    def test_host_override(self):
        p = _build_parser()
        args = p.parse_args(["--host", "10.0.0.1", "status"])
        assert args.host == "10.0.0.1"

    def test_timeout_override(self):
        p = _build_parser()
        args = p.parse_args(["--timeout", "10", "status"])
        assert args.timeout == 10.0

    def test_web_accepts_radio_connection_options_after_command(self, tmp_path):
        pw_file = tmp_path / "pw.txt"
        pw_file.write_text("secret\n", encoding="utf-8")

        p = _build_parser()
        args = p.parse_args(
            [
                "web",
                "--radio-host",
                "192.168.55.40",
                "--radio-user",
                "moroz",
                "--radio-pass-file",
                str(pw_file),
                "--host",
                "127.0.0.1",
                "--port",
                "8080",
            ]
        )

        assert args.command == "web"
        assert args.host == "192.168.55.40"
        assert args.user == "moroz"
        assert args.pass_file == str(pw_file)
        assert args.web_host == "127.0.0.1"
        assert args.web_port == 8080

    def test_web_warns_when_host_looks_like_radio_ip(self):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args(["web", "--host", "192.168.55.40"])

        assert args.web_host == "192.168.55.40"
        assert args.host == _HOST_NOT_SET
        assert "--radio-host" in mock_stderr.getvalue()

    def test_discover_web_common_mistake_gets_human_hint(self):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            with pytest.raises(SystemExit):
                p.parse_args(
                    [
                        "discover",
                        "--backend",
                        "lan",
                        "--host",
                        "192.168.55.40",
                        "--user",
                        "moroz",
                        "--password",
                        "secret",
                        "web",
                    ]
                )

        err = mock_stderr.getvalue()
        assert "do not combine 'discover' and 'web'" in err
        assert "rigplane --model IC-7610 web --radio-host 192.168.1.50" in err

    def test_web_help_does_not_print_error_hint(self):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            with pytest.raises(SystemExit) as exc_info:
                p.parse_args(["web", "--radio-host", "192.168.55.40", "--help"])

        assert exc_info.value.code == 0
        assert "Hint:" not in mock_stderr.getvalue()

    def test_global_pass_warning_still_suggests_pass_file(self, monkeypatch):
        """Global --pass keeps the --pass-file guidance (MOR-3092)."""
        monkeypatch.delenv("ICOM_PASS", raising=False)
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            p.parse_args(["--pass", "global-secret", "status"])
        err = mock_stderr.getvalue()
        assert "DeprecationWarning" in err
        assert "--pass-file PATH" in err
        assert "--radio-pass-file" not in err
        assert "global-secret" not in err

    def _parse_web_password(self, flag: str):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args(["web", flag, "web-cli-secret"])
        return args, mock_stderr.getvalue()

    def test_web_radio_password_warns_radio_pass_file(self):
        args, err = self._parse_web_password("--radio-password")
        assert args.password_cli == "web-cli-secret"
        assert "DeprecationWarning" in err
        assert "--radio-pass-file" in err
        assert "--pass-file PATH" not in err
        assert "web-cli-secret" not in err

    def test_web_password_alias_warns_radio_pass_file(self):
        args, err = self._parse_web_password("--password")
        assert args.password_cli == "web-cli-secret"
        assert "--password" in err
        assert "--radio-pass-file" in err
        assert "web-cli-secret" not in err

    def test_web_radio_pass_file_parses_without_warning(self, tmp_path):
        pw_file = tmp_path / "pw.txt"
        pw_file.write_text("file-secret\n", encoding="utf-8")
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args(["web", "--radio-pass-file", str(pw_file)])
        assert args.pass_file == str(pw_file)
        assert _resolve_password(args) == "file-secret"
        assert "DeprecationWarning" not in mock_stderr.getvalue()

    def test_no_command_prints_help(self):
        p = _build_parser()
        args = p.parse_args([])
        assert args.command is None


class TestServeSubcommand:
    def test_serve_registered(self):
        p = _build_parser()
        args = p.parse_args(["serve"])
        assert args.command == "serve"

    def test_serve_default_host(self):
        p = _build_parser()
        args = p.parse_args(["serve"])
        assert args.serve_host == "0.0.0.0"

    def test_serve_default_port(self):
        p = _build_parser()
        args = p.parse_args(["serve"])
        assert args.serve_port == 4532

    def test_serve_host_override(self):
        p = _build_parser()
        args = p.parse_args(["serve", "--host", "127.0.0.1"])
        assert args.serve_host == "127.0.0.1"

    def test_serve_port_override(self):
        p = _build_parser()
        args = p.parse_args(["serve", "--port", "14532"])
        assert args.serve_port == 14532

    def test_serve_read_only_default(self):
        p = _build_parser()
        args = p.parse_args(["serve"])
        assert args.read_only is False

    def test_serve_read_only_flag(self):
        p = _build_parser()
        args = p.parse_args(["serve", "--read-only"])
        assert args.read_only is True

    def test_serve_max_clients(self):
        p = _build_parser()
        args = p.parse_args(["serve", "--max-clients", "5"])
        assert args.max_clients == 5

    def test_serve_max_clients_default(self):
        p = _build_parser()
        args = p.parse_args(["serve"])
        assert args.max_clients == 10

    def test_serve_cache_ttl(self):
        p = _build_parser()
        args = p.parse_args(["serve", "--cache-ttl", "1.0"])
        assert args.cache_ttl == 1.0

    def test_serve_cache_ttl_default(self):
        p = _build_parser()
        args = p.parse_args(["serve"])
        assert args.cache_ttl == 0.2

    def test_serve_radio_host_unaffected(self):
        """Radio --host is independent of serve --host."""
        p = _build_parser()
        args = p.parse_args(["--host", "192.168.1.200", "serve"])
        assert args.host == "192.168.1.200"
        assert args.serve_host == "0.0.0.0"


class TestMainEntryPoint:
    def test_no_args_prints_help(self):
        with patch("sys.argv", ["rigplane"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 0


def _run_main_serve(env_overrides: dict[str, str] | None = None) -> int:
    """Run main() for 'serve' command, intercepting os._exit and the event loop.

    main() uses asyncio.new_event_loop() + loop.run_until_complete() for serve,
    then calls os._exit(). We must intercept os._exit to capture the exit code
    and prevent process termination.
    """
    exit_code = -1

    def fake_exit(code: int) -> None:
        nonlocal exit_code
        exit_code = code
        raise SystemExit(code)

    env = {"ICOM_PID_FILE": "", **(env_overrides or {})}
    with patch.dict("os.environ", env, clear=False):
        with patch("sys.argv", ["rigplane", "--host", "127.0.0.1", "serve"]):
            with patch("rigplane.cli._run", new_callable=AsyncMock, return_value=0):
                with patch("rigplane.cli.os._exit", side_effect=fake_exit):
                    with pytest.raises(SystemExit):
                        main()
    return exit_code


def _capture_main_serve_log_path(
    env_overrides: dict[str, str] | None = None,
) -> Path | None:
    captured: dict[str, Path] = {}

    class _Handler(logging.NullHandler):
        def __init__(self, filename: Path, *args: object, **kwargs: object) -> None:
            super().__init__()
            captured["path"] = Path(filename)

    env = {"ICOM_PID_FILE": "", "ICOM_LOG_FILE": "", **(env_overrides or {})}
    with patch.dict("os.environ", env, clear=False):
        with patch("sys.argv", ["rigplane", "--host", "127.0.0.1", "serve"]):
            with patch("rigplane.cli._run", new_callable=AsyncMock, return_value=0):
                with patch(
                    "rigplane.cli.os._exit",
                    side_effect=lambda code: (_ for _ in ()).throw(SystemExit(code)),
                ):
                    with patch("rigplane.cli.RotatingFileHandler", _Handler):
                        with pytest.raises(SystemExit):
                            main()
    return captured.get("path")


class TestDaemonLogDefaults:
    def test_daemon_log_default_uses_platform_cache_not_cwd(
        self, tmp_path, monkeypatch
    ):
        cache_root = tmp_path / "cache"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            platformdirs,
            "user_cache_path",
            lambda app: cache_root / app,
        )

        log_path = _capture_main_serve_log_path()

        assert log_path == cache_root / "rigplane" / "logs" / "rigplane.log"

    def test_daemon_log_default_honors_rigplane_log_dir(self, tmp_path):
        log_dir = tmp_path / "custom-logs"

        log_path = _capture_main_serve_log_path({"RIGPLANE_LOG_DIR": str(log_dir)})

        assert log_path == log_dir / "rigplane.log"

    def test_daemon_log_explicit_icom_log_file_still_wins(self, tmp_path):
        explicit = tmp_path / "explicit.log"

        log_path = _capture_main_serve_log_path(
            {
                "RIGPLANE_LOG_DIR": str(tmp_path / "ignored"),
                "ICOM_LOG_FILE": str(explicit),
            }
        )

        assert log_path == explicit

    def test_daemon_log_off_still_disables_file_handler(self, tmp_path):
        log_path = _capture_main_serve_log_path(
            {
                "RIGPLANE_LOG_DIR": str(tmp_path / "ignored"),
                "ICOM_LOG_FILE": "off",
            }
        )

        assert log_path is None


@pytest.fixture
def _restore_process_signal_handlers():
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)


class TestSigtermShutdown:
    def test_teardown_ignores_sigterm_and_sigint_before_loop_close(
        self, _restore_process_signal_handlers
    ):
        async def _raise_interrupt(*_args, **_kwargs):
            raise KeyboardInterrupt

        seen: dict[str, object] = {}
        real_new_event_loop = __import__("asyncio").new_event_loop

        def _wrap_loop():
            loop = real_new_event_loop()
            real_close = loop.close

            def _close():
                seen["sigterm"] = signal.getsignal(signal.SIGTERM)
                seen["sigint"] = signal.getsignal(signal.SIGINT)
                real_close()

            loop.close = _close
            return loop

        with patch.dict("os.environ", {"ICOM_PID_FILE": "", "ICOM_LOG_FILE": "off"}):
            with patch("sys.argv", ["rigplane", "--host", "127.0.0.1", "serve"]):
                with patch("rigplane.cli._run", side_effect=_raise_interrupt):
                    with patch(
                        "rigplane.cli.os._exit",
                        side_effect=lambda code: (_ for _ in ()).throw(
                            SystemExit(code)
                        ),
                    ):
                        with patch(
                            "rigplane.cli.asyncio.new_event_loop",
                            side_effect=_wrap_loop,
                        ):
                            with pytest.raises(SystemExit) as exc:
                                main()

        assert seen["sigterm"] is signal.SIG_IGN
        assert seen["sigint"] is signal.SIG_IGN
        assert exc.value.code == 130

    def test_first_sigterm_raises_and_then_ignores_sigterm(
        self, _restore_process_signal_handlers
    ):
        installed: dict[str, object] = {}
        real_signal = signal.signal

        def _capture(sig, handler):
            if sig == signal.SIGTERM and handler is not signal.SIG_IGN:
                installed["handler"] = handler
            return real_signal(sig, handler)

        with patch.dict("os.environ", {"ICOM_PID_FILE": "", "ICOM_LOG_FILE": "off"}):
            with patch("sys.argv", ["rigplane", "--host", "127.0.0.1", "serve"]):
                with patch("rigplane.cli._run", new_callable=AsyncMock, return_value=0):
                    with patch(
                        "rigplane.cli.os._exit",
                        side_effect=lambda code: (_ for _ in ()).throw(
                            SystemExit(code)
                        ),
                    ):
                        with patch("rigplane.cli.signal.signal", side_effect=_capture):
                            with pytest.raises(SystemExit):
                                main()

        # Install the captured handler the way main() does, then deliver
        # SIGTERM through the process so the handler's own signal.signal
        # call is the one the kernel will see on a second SIGTERM.
        signal.signal(signal.SIGTERM, installed["handler"])
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGTERM)
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN


class TestPidFile:
    """PID file is optional and only used for daemon-like commands (web, serve)."""

    def test_pid_file_not_created_when_icom_pid_file_unset(self):
        """Without ICOM_PID_FILE, Path.write_text is not called for PID."""
        code = _run_main_serve({"ICOM_PID_FILE": ""})
        assert code == 0

    def test_pid_file_created_for_serve_when_icom_pid_file_set(self, tmp_path):
        """With ICOM_PID_FILE set, serve writes PID to that path and removes it on exit."""
        pid_path = tmp_path / "icom.pid"
        code = _run_main_serve({"ICOM_PID_FILE": str(pid_path)})
        assert code == 0
        assert not pid_path.exists()  # removed before os._exit

    def test_pid_file_not_created_for_status_even_when_icom_pid_file_set(
        self, tmp_path
    ):
        """With ICOM_PID_FILE set, status (non-daemon) does not write a PID file."""
        pid_path = tmp_path / "icom.pid"
        with patch.dict("os.environ", {"ICOM_PID_FILE": str(pid_path)}, clear=False):
            with patch("sys.argv", ["rigplane", "--host", "127.0.0.1", "status"]):
                with patch("rigplane.cli._run", new_callable=AsyncMock, return_value=0):
                    with patch(
                        "rigplane.cli.os._exit",
                        side_effect=lambda c: (_ for _ in ()).throw(SystemExit(c)),
                    ):
                        with pytest.raises(SystemExit) as exc:
                            main()
                        assert exc.value.code == 0
        assert not pid_path.exists()


class TestBackendArgs:
    def test_backend_default_is_none(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.backend is None

    def test_backend_lan_explicit(self):
        p = _build_parser()
        args = p.parse_args(["--backend", "lan", "status"])
        assert args.backend == "lan"

    def test_backend_serial(self):
        p = _build_parser()
        args = p.parse_args(
            ["--backend", "serial", "--serial-port", "/dev/tty.test", "status"]
        )
        assert args.backend == "serial"
        assert args.serial_port == "/dev/tty.test"

    def test_backend_rigctld(self):
        p = _build_parser()
        args = p.parse_args(["--backend", "rigctld", "--host", "localhost", "status"])
        assert args.backend == "rigctld"

    def test_serial_port_flag(self):
        p = _build_parser()
        args = p.parse_args(["--serial-port", "/dev/tty.usbmodem1", "status"])
        assert args.serial_port == "/dev/tty.usbmodem1"

    def test_serial_baud_default(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.serial_baud is None  # resolved per-backend in _build_backend_config

    def test_serial_baud_override(self):
        p = _build_parser()
        args = p.parse_args(["--serial-baud", "57600", "status"])
        assert args.serial_baud == 57600

    def test_serial_ptt_mode_default(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.serial_ptt_mode == "civ"

    def test_serial_ptt_mode_override(self):
        p = _build_parser()
        args = p.parse_args(
            ["--serial-ptt-mode", "civ", "--backend", "serial", "status"]
        )
        assert args.serial_ptt_mode == "civ"

    def test_rx_device_default_none(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.rx_device is None

    def test_rx_device_override(self):
        p = _build_parser()
        args = p.parse_args(["--rx-device", "IC-7610 USB Audio", "status"])
        assert args.rx_device == "IC-7610 USB Audio"

    def test_usb_capture_mode_default_is_shared(self, monkeypatch):
        monkeypatch.delenv("ICOM_USB_CAPTURE_MODE", raising=False)
        args = _build_parser().parse_args(["status"])
        assert args.usb_capture_mode == "shared"

    def test_usb_capture_mode_override(self):
        args = _build_parser().parse_args(
            ["--usb-capture-mode", "exclusive-preferred", "status"]
        )
        assert args.usb_capture_mode == "exclusive-preferred"

    def test_usb_capture_mode_env(self, monkeypatch):
        monkeypatch.setenv("ICOM_USB_CAPTURE_MODE", "exclusive-preferred")
        args = _build_parser().parse_args(["status"])
        assert args.usb_capture_mode == "exclusive-preferred"

    def test_usb_capture_mode_rejects_unknown_value(self):
        with pytest.raises(SystemExit):
            _build_parser().parse_args(["--usb-capture-mode", "raw", "status"])

    def test_tx_device_default_none(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.tx_device is None

    def test_tx_device_override(self):
        p = _build_parser()
        args = p.parse_args(["--tx-device", "BlackHole 2ch", "status"])
        assert args.tx_device == "BlackHole 2ch"

    def test_list_audio_devices_flag(self):
        p = _build_parser()
        args = p.parse_args(["--list-audio-devices"])
        assert args.list_audio_devices is True

    def test_list_audio_devices_default_false(self):
        p = _build_parser()
        args = p.parse_args(["status"])
        assert args.list_audio_devices is False

    def test_backend_invalid_rejected(self):
        p = _build_parser()
        with pytest.raises(SystemExit):
            p.parse_args(["--backend", "zigbee", "status"])


class TestBuildBackendConfig:
    async def test_lan_default(self):
        p = _build_parser()
        args = p.parse_args(["--host", "192.168.1.1", "--model", "IC-7610", "status"])
        config = await _build_backend_config(args)
        assert isinstance(config, LanBackendConfig)
        assert config.backend == "lan"
        assert config.host == "192.168.1.1"
        assert config.port == 50001

    async def test_lan_preserves_user_pass(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--host",
                "10.0.0.1",
                "--user",
                "admin",
                "--pass",
                "secret",
                "--model",
                "IC-7610",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, LanBackendConfig)
        assert config.username == "admin"
        assert config.password == "secret"

    async def test_lan_custom_port(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--host",
                "10.0.0.1",
                "--control-port",
                "50010",
                "--model",
                "IC-7610",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, LanBackendConfig)
        assert config.port == 50010

    async def test_serial_config_built(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--backend",
                "serial",
                "--serial-port",
                "/dev/tty.usb0",
                "--model",
                "IC-7300",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)
        assert config.backend == "serial"
        assert config.device == "/dev/tty.usb0"
        assert config.baudrate == 115200

    async def test_serial_baud_passed(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--backend",
                "serial",
                "--serial-port",
                "/dev/tty.usb0",
                "--serial-baud",
                "9600",
                "--model",
                "IC-7300",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)
        assert config.baudrate == 9600

    async def test_serial_rx_tx_device(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--backend",
                "serial",
                "--serial-port",
                "/dev/tty.usb0",
                "--rx-device",
                "IC-7610 RX",
                "--tx-device",
                "IC-7610 TX",
                "--model",
                "IC-7300",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)
        assert config.rx_device == "IC-7610 RX"
        assert config.tx_device == "IC-7610 TX"

    @pytest.mark.parametrize(
        "backend,config_type",
        [
            ("serial", SerialBackendConfig),
            ("yaesu-cat", YaesuCatBackendConfig),
        ],
    )
    async def test_usb_capture_mode_reaches_the_backend_config(
        self, backend, config_type
    ):
        args = _build_parser().parse_args(
            [
                "--backend",
                backend,
                "--serial-port",
                "/dev/tty.usb0",
                "--usb-capture-mode",
                "exclusive-preferred",
                "--model",
                "IC-7300" if backend == "serial" else "FTX-1",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, config_type)
        assert config.capture_mode == "exclusive-preferred"

    async def test_serial_ptt_mode_passed(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--backend",
                "serial",
                "--serial-port",
                "/dev/tty.usb0",
                "--serial-ptt-mode",
                "civ",
                "--model",
                "IC-7300",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)
        assert config.ptt_mode == "civ"

    async def test_serial_missing_port_triggers_discovery(self):
        """When --backend serial is set without --serial-port, auto-discovery runs."""
        p = _build_parser()
        args = p.parse_args(["--backend", "serial", "--model", "IC-7300", "status"])
        # Discovery finds nothing → sys.exit(1)
        with patch(
            "rigplane.discovery.discover_serial_radios", AsyncMock(return_value=[])
        ):
            with pytest.raises(SystemExit):
                await _build_backend_config(args)

    async def test_serial_inferred_from_serial_port(self):
        """--serial-port without --backend infers serial backend."""
        p = _build_parser()
        args = p.parse_args(
            ["--serial-port", "/dev/tty.usb0", "--model", "IC-7300", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)
        assert config.device == "/dev/tty.usb0"


class TestBackendInferenceFromModel:
    """MOR-2926: --backend omitted follows the model's [protocol] type."""

    async def test_ftx1_infers_yaesu_cat(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "FTX-1", "--serial-port", "/dev/ttyUSB0", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, YaesuCatBackendConfig)
        assert config.device == "/dev/ttyUSB0"
        assert config.model == "FTX-1"

    async def test_ftx1_web_infers_yaesu_cat(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "FTX-1", "--serial-port", "/dev/ttyUSB0", "web"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, YaesuCatBackendConfig)
        assert config.device == "/dev/ttyUSB0"

    async def test_icom_serial_inference_unchanged(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "IC-7300", "--serial-port", "/dev/ttyUSB0", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)
        assert config.model == "IC-7300"

    async def test_civ_lan_inference_unchanged(self):
        p = _build_parser()
        args = p.parse_args(["--model", "IC-7300", "--host", "1.2.3.4", "status"])
        config = await _build_backend_config(args)
        assert isinstance(config, LanBackendConfig)
        assert config.model == "IC-7300"

    async def test_no_model_serial_is_refused(self):
        p = _build_parser()
        args = p.parse_args(["--serial-port", "/dev/ttyUSB0", "status"])
        with pytest.raises(ValueError, match="Specify the radio model"):
            await _build_backend_config(args)

    async def test_no_model_lan_is_refused(self):
        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "status"])
        with pytest.raises(ValueError, match="Specify the radio model"):
            await _build_backend_config(args)

    async def test_unsupported_protocol_refused(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "TX-500", "--serial-port", "/dev/ttyUSB0", "status"]
        )
        with pytest.raises(ValueError, match="kenwood_cat"):
            await _build_backend_config(args)

    async def test_unsupported_protocol_message_names_no_backend(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "TX-500", "--serial-port", "/dev/ttyUSB0", "status"]
        )
        with pytest.raises(ValueError, match="no backend supports"):
            await _build_backend_config(args)

    async def test_missing_protocol_refused(self, monkeypatch):
        from types import SimpleNamespace

        fake = SimpleNamespace(
            id="fake_1",
            model="FAKE-1",
            civ_addr=0x01,
            default_baud=9600,
            protocol_type=None,
            has_lan=False,
        )
        monkeypatch.setattr(
            "rigplane.profiles.rig_loader.discover_available_rigs",
            lambda _d: {"FAKE-1": fake},
        )
        p = _build_parser()
        args = p.parse_args(
            ["--model", "FAKE-1", "--serial-port", "/dev/ttyUSB0", "status"]
        )
        with pytest.raises(ValueError, match="no backend supports"):
            await _build_backend_config(args)

    async def test_inferred_yaesu_ignores_host_with_warning(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--model",
                "FTX-1",
                "--serial-port",
                "/dev/ttyUSB0",
                "--host",
                "1.2.3.4",
                "status",
            ]
        )
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            config = await _build_backend_config(args)
        assert isinstance(config, YaesuCatBackendConfig)
        err = mock_stderr.getvalue()
        assert "--host is ignored" in err
        assert "yaesu-cat" in err

    async def test_explicit_backend_wins_over_model(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--model",
                "FTX-1",
                "--serial-port",
                "/dev/ttyUSB0",
                "--backend",
                "serial",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)

    async def test_explicit_lan_wins_over_yaesu_model(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "FTX-1", "--host", "1.2.3.4", "--backend", "lan", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, LanBackendConfig)

    async def test_rigctld_stays_explicit(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "FTX-1", "--host", "1.2.3.4", "--backend", "rigctld", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, RigctldBackendConfig)

    async def test_inferred_yaesu_default_baud(self):
        p = _build_parser()
        args = p.parse_args(
            ["--model", "FTX-1", "--serial-port", "/dev/ttyUSB0", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, YaesuCatBackendConfig)
        assert config.baudrate == 38400

    def test_backend_help_mentions_model_inference(self):
        p = _build_parser()
        for action in p._actions:
            if action.dest == "backend":
                assert "inferred from the model" in action.help.lower()
                break
        else:
            pytest.fail("--backend argument not found in parser")


class TestAutoDiscovery:
    """Tests for auto-discovery when --host / --serial-port not provided."""

    async def test_lan_discovery_single_radio(self):
        p = _build_parser()
        args = p.parse_args(["--model", "IC-7610", "status"])
        with patch(
            "rigplane.discovery.discover_lan_radios",
            AsyncMock(return_value=[{"host": "10.0.0.42", "remote_id": 1}]),
        ):
            config = await _build_backend_config(args)
        assert isinstance(config, LanBackendConfig)
        assert config.host == "10.0.0.42"

    async def test_lan_discovery_no_radios_exits(self):
        p = _build_parser()
        args = p.parse_args(["--model", "IC-7610", "status"])
        with patch(
            "rigplane.discovery.discover_lan_radios",
            AsyncMock(return_value=[]),
        ):
            with pytest.raises(SystemExit):
                await _build_backend_config(args)

    async def test_lan_discovery_multiple_radios_exits(self):
        p = _build_parser()
        args = p.parse_args(["--model", "IC-7610", "status"])
        with patch(
            "rigplane.discovery.discover_lan_radios",
            AsyncMock(
                return_value=[
                    {"host": "10.0.0.1", "remote_id": 1},
                    {"host": "10.0.0.2", "remote_id": 2},
                ]
            ),
        ):
            with pytest.raises(SystemExit):
                await _build_backend_config(args)

    async def test_explicit_host_skips_discovery(self):
        p = _build_parser()
        args = p.parse_args(["--host", "192.168.1.1", "--model", "IC-7610", "status"])
        # No mock needed — discovery should not be called.
        config = await _build_backend_config(args)
        assert config.host == "192.168.1.1"

    async def test_backend_inferred_from_serial_port(self):
        p = _build_parser()
        args = p.parse_args(
            ["--serial-port", "/dev/ttyUSB0", "--model", "IC-7300", "status"]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, SerialBackendConfig)

    async def test_rigctld_backend_uses_external_default_port(self):
        p = _build_parser()
        args = p.parse_args(["--backend", "rigctld", "--host", "localhost", "status"])
        config = await _build_backend_config(args)
        assert isinstance(config, RigctldBackendConfig)
        assert config.host == "localhost"
        assert config.port == 4532

    async def test_web_rigctld_backend_ignores_server_port_for_radio_port(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "web",
                "--radio-backend",
                "rigctld",
                "--radio-host",
                "localhost",
                "--port",
                "8081",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, RigctldBackendConfig)
        assert config.port == 4532
        assert args.web_port == 8081

    async def test_rigctld_backend_honors_explicit_control_port(self):
        p = _build_parser()
        args = p.parse_args(
            [
                "--backend",
                "rigctld",
                "--host",
                "localhost",
                "--control-port",
                "4540",
                "status",
            ]
        )
        config = await _build_backend_config(args)
        assert isinstance(config, RigctldBackendConfig)
        assert config.port == 4540


class TestPresets:
    """Tests for --preset flag expansion."""

    async def test_preset_digimode_enables_bridge_and_wsjtx(self):
        from rigplane.cli import _apply_preset

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])
        _apply_preset(args, "digimode")
        assert args.web_bridge == "auto"
        assert args.wsjtx_compat is True
        assert args.web_rigctld is True

    async def test_preset_does_not_override_explicit_flags(self):
        from rigplane.cli import _apply_preset

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web", "--bridge", "MyDevice"])
        _apply_preset(args, "digimode")
        # User's explicit --bridge should NOT be overridden.
        assert args.web_bridge == "MyDevice"

    def test_unknown_preset_exits(self):
        from rigplane.cli import _apply_preset

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])
        with pytest.raises(SystemExit):
            _apply_preset(args, "nonexistent")


class TestBridgeGainArguments:
    @pytest.mark.parametrize(
        ("command", "option"),
        [
            (["audio", "bridge"], "--input-gain-db"),
            (["audio", "bridge"], "--output-gain-db"),
            (["web"], "--bridge-input-gain-db"),
            (["web"], "--bridge-output-gain-db"),
        ],
    )
    @pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
    def test_bridge_gain_rejects_non_finite_arguments(self, command, option, value):
        with pytest.raises(SystemExit) as exc:
            _build_parser().parse_args([*command, f"{option}={value}"])

        assert exc.value.code == 2

    def test_audio_bridge_gain_defaults_are_zero_db(self):
        args = _build_parser().parse_args(["audio", "bridge"])

        assert args.input_gain_db == 0.0
        assert args.output_gain_db == 0.0

    def test_audio_bridge_accepts_input_and_output_gain(self):
        args = _build_parser().parse_args(
            [
                "audio",
                "bridge",
                "--input-gain-db",
                "6.0",
                "--output-gain-db",
                "-10.0",
            ]
        )

        assert args.input_gain_db == 6.0
        assert args.output_gain_db == -10.0

    def test_web_bridge_gain_defaults_are_zero_db(self):
        args = _build_parser().parse_args(["web"])

        assert args.web_bridge_input_gain_db == 0.0
        assert args.web_bridge_output_gain_db == 0.0

    def test_web_accepts_bridge_input_and_output_gain(self):
        args = _build_parser().parse_args(
            [
                "web",
                "--bridge-input-gain-db",
                "3.0",
                "--bridge-output-gain-db",
                "-10.0",
            ]
        )

        assert args.web_bridge_input_gain_db == 3.0
        assert args.web_bridge_output_gain_db == -10.0


class TestWebRigctldDefault:
    """Issue #1089: rigctld is on by default with --no-rigctld opt-out."""

    def test_parser_default_enables_rigctld(self):
        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])
        assert args.web_rigctld is True
        assert args.web_rigctld_port == 4532

    def test_parser_no_rigctld_flag_disables(self):
        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web", "--no-rigctld"])
        assert args.web_rigctld is False

    async def test_cli_web_default_rigctld(self, capsys):
        """rigctld starts by default (no flag passed) and banner shows it."""
        import asyncio

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"

        started = []

        class FakeRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg
                self.allow_not_ready = allow_not_ready

            async def start(self):
                started.append((self.cfg.port, self.allow_not_ready))

            async def stop(self):
                pass

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                pass

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
        ):
            rc = await _cmd_web(radio, args)

        assert rc == 0
        assert started == [(4532, True)], (
            "rigctld should start on default port 4532 tolerating a not-ready radio"
        )
        out = capsys.readouterr().out
        assert "rigctld:" in out
        assert "4532" in out

    @pytest.mark.asyncio
    async def test_cli_web_managed_rigctld_receives_exact_authority_and_service(
        self,
    ) -> None:
        import asyncio

        from rigplane.cli import _cmd_web

        authority = object()
        command_service = object()
        composition = MagicMock(authority=authority)
        composition.bind_state_store = AsyncMock()
        captured: dict[str, object] = {}
        web_stores: list[object] = []
        attached: list[object] = []
        rigctlds: list[object] = []
        command_queue = object()

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                self.command_service = command_service
                self.command_queue = command_queue
                self.command_state_store = object()
                web_stores.append(self.command_state_store)

            def attach_rigctl_channel(self, open_channel):
                attached.append(open_channel)

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        class FakeRigctldServer:
            def __init__(self, _radio, _cfg, **kwargs):
                captured.update(kwargs)
                rigctlds.append(self)

            def open_channel(self, _reader, _writer, _owner):
                return None

            async def start(self):
                pass

            async def stop(self):
                pass

        args = _build_parser().parse_args(["--host", "1.2.3.4", "web"])
        args.web_bridge = None
        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
            patch(
                "rigplane.web.web_startup.prepare_managed_tx_observation_generation",
                return_value=3,
            ),
            patch("rigplane.web.web_startup.attach_managed_tx_composition"),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        ):
            assert (
                await _cmd_web(AsyncMock(), args, managed_tx_composition=composition)
                == 0
            )

        assert captured == {
            "allow_not_ready": True,
            "managed_tx_authority": authority,
            "command_queue": command_queue,
            "command_service": command_service,
        }
        # MOR-3536: the managed rigctld serves /api/v1/rigctl.
        assert attached == [rigctlds[0].open_channel]
        composition.bind_state_store.assert_awaited_once_with(web_stores[0])

    @pytest.mark.asyncio
    async def test_cli_web_managed_rigctld_does_not_retry_legacy_constructor(
        self,
    ) -> None:
        from rigplane.cli import _cmd_web

        composition = MagicMock(authority=object())
        composition.bind_state_store = AsyncMock()

        class FakeWebServer:
            command_service = object()
            command_queue = object()

            def __init__(self, _radio, _cfg):
                self.command_state_store = object()

        class LegacyOnlyRigctldServer:
            def __init__(self, _radio, _cfg, *, allow_not_ready=False):
                pass

        args = _build_parser().parse_args(["--host", "1.2.3.4", "web"])
        args.web_bridge = None
        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", LegacyOnlyRigctldServer),
            patch(
                "rigplane.web.web_startup.prepare_managed_tx_observation_generation",
                return_value=3,
            ),
            patch("rigplane.web.web_startup.attach_managed_tx_composition"),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        ):
            with pytest.raises(TypeError, match="managed_tx_authority"):
                await _cmd_web(AsyncMock(), args, managed_tx_composition=composition)

    async def test_cli_web_direct_lan_wsjtx_configures_data2_lan(self, capsys):
        """Direct Icom LAN backend maps WSJT-X packet mode to DATA2/LAN."""
        import asyncio

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"
        radio.backend_id = "rigplane"
        radio.profile = MagicMock(data_mode_count=3)
        captured = []

        class FakeRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg
                captured.append(cfg)

            async def start(self):
                pass

            async def stop(self):
                pass

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                pass

            async def start_audio_bridge(self, **_kwargs):
                return "RX+TX"

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web", "--wsjtx-compat"])
        args.web_bridge = None

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        ):
            rc = await _cmd_web(radio, args)

        assert rc == 0
        assert len(captured) == 1
        assert captured[0].wsjtx_compat is True
        assert captured[0].wsjtx_data_mode == 2
        assert captured[0].wsjtx_data_mod_input == 5
        capsys.readouterr()

    async def test_cli_web_serial_bridge_wsjtx_keeps_legacy_data1(self, capsys):
        """USB/serial backend keeps DATA1 even when local bridge is enabled."""
        import asyncio

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"
        radio.backend_id = "icom_serial"
        radio.profile = MagicMock(data_mode_count=3)
        captured = []

        class FakeRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg
                captured.append(cfg)

            async def start(self):
                pass

            async def stop(self):
                pass

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                pass

            async def start_audio_bridge(self, **_kwargs):
                return "RX+TX"

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        p = _build_parser()
        args = p.parse_args(
            [
                "--backend",
                "serial",
                "--serial-port",
                "/dev/tty.usbmodem",
                "web",
                "--bridge",
                "BlackHole 16ch",
                "--wsjtx-compat",
            ]
        )

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
        ):
            rc = await _cmd_web(radio, args)

        assert rc == 0
        assert len(captured) == 1
        assert captured[0].wsjtx_compat is True
        assert captured[0].wsjtx_data_mode is None
        assert captured[0].wsjtx_data_mod_input is None
        assert "active (RX+TX)" in capsys.readouterr().out

    async def test_cli_web_direct_lan_single_data_profile_keeps_legacy_data1(
        self, capsys
    ):
        """Single-DATA radios cannot be steered to DATA2."""
        import asyncio

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-705"
        radio.backend_id = "rigplane"
        radio.profile = MagicMock(data_mode_count=1)
        captured = []

        class FakeRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg
                captured.append(cfg)

            async def start(self):
                pass

            async def stop(self):
                pass

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                pass

            async def start_audio_bridge(self, **_kwargs):
                return "RX+TX"

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web", "--wsjtx-compat"])
        args.web_bridge = None

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        ):
            rc = await _cmd_web(radio, args)

        assert rc == 0
        assert len(captured) == 1
        assert captured[0].wsjtx_compat is True
        assert captured[0].wsjtx_data_mode is None
        assert captured[0].wsjtx_data_mod_input is None
        capsys.readouterr()

    async def test_cli_web_wsjtx_uses_audio_route_policy_not_backend_guard(
        self, capsys
    ):
        """Rigctld WSJT-X policy comes from AudioRoute, not raw backend_id."""
        import asyncio

        from rigplane.audio.route import (
            AudioRoute,
            DataModePolicy,
            RadioTransport,
            RxAudioSource,
            TxAudioSource,
        )
        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"
        radio.backend_id = "rigplane"
        radio.profile = MagicMock(data_mode_count=3)
        captured = []

        class FakeRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                captured.append(cfg)

            async def start(self):
                pass

            async def stop(self):
                pass

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                pass

            async def start_audio_bridge(self, **_kwargs):
                return "RX+TX"

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        unavailable_route = AudioRoute(
            radio_transport=RadioTransport.UNKNOWN,
            tx_audio_source=TxAudioSource.UNAVAILABLE,
            rx_audio_source=RxAudioSource.UNAVAILABLE,
            data_mode_policy=DataModePolicy.LEGACY,
            bridge_required=False,
        )

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web", "--wsjtx-compat"])
        args.web_bridge = None

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", FakeRigctldServer),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
            patch("rigplane.cli.resolve_audio_route", return_value=unavailable_route),
        ):
            rc = await _cmd_web(radio, args)

        assert rc == 0
        assert len(captured) == 1
        assert captured[0].wsjtx_compat is True
        assert captured[0].wsjtx_data_mode is None
        assert captured[0].wsjtx_data_mod_input is None
        capsys.readouterr()

    async def test_cli_web_no_rigctld_opt_out(self, capsys):
        """`--no-rigctld` disables rigctld; banner omits the rigctld line."""
        import asyncio

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"

        class ExplodingRigctldServer:
            def __init__(self, *_args, **_kwargs):
                raise AssertionError(
                    "rigctld must not be constructed when --no-rigctld is set"
                )

        class FakeWebServer:
            def __init__(self, _radio, _cfg):
                pass

            async def serve_forever(self, *, on_started=None):
                on_started()
                raise asyncio.CancelledError

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web", "--no-rigctld"])

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", ExplodingRigctldServer),
        ):
            rc = await _cmd_web(radio, args)

        assert rc == 0
        out = capsys.readouterr().out
        assert "rigctld:" not in out

    async def test_cli_web_rigctld_port_busy_aborts_startup(self, caplog):
        """MOR-1437: EADDRINUSE on rigctld aborts startup — no silent degrade.

        A busy rigctld port most often means an orphaned rigplane instance is
        already holding the radio session; starting anyway risks serial
        multiple-access. The owner ruling is that the application must NOT
        start in this case (``--no-rigctld`` remains the explicit opt-out).
        """
        import errno
        import logging

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"

        class BusyRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg

            async def start(self):
                raise OSError(errno.EADDRINUSE, "Address already in use")

            async def stop(self):  # pragma: no cover - never called
                pass

        class FakeWebServer:  # pragma: no cover - web must not start
            def __init__(self, _radio, _cfg):
                pass

            async def serve_forever(self, *, on_started=None):
                raise AssertionError("web must not start when rigctld fails hard")

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", BusyRigctldServer),
            caplog.at_level(logging.ERROR, logger="rigplane.cli"),
        ):
            with pytest.raises(OSError) as exc_info:
                await _cmd_web(radio, args)

        assert exc_info.value.errno == errno.EADDRINUSE
        # ERROR-level log must name the remedy — lsof and --no-rigctld.
        messages = [
            rec.message for rec in caplog.records if rec.levelno >= logging.ERROR
        ]
        assert any(
            "rigctld" in msg.lower() and "4532" in msg and "lsof" in msg.lower()
            for msg in messages
        ), f"expected actionable ERROR log naming lsof remedy, got {messages}"
        assert any("--no-rigctld" in msg for msg in messages), (
            f"expected the --no-rigctld opt-out to be named, got {messages}"
        )

    async def test_cli_web_rigctld_eacces_surfaces(self, caplog):
        """EACCES (privileged port) must NOT degrade silently — surfaces as error."""
        import errno
        import logging

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"

        class PrivilegedRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg

            async def start(self):
                raise OSError(errno.EACCES, "Permission denied")

            async def stop(self):  # pragma: no cover - never called
                pass

        class FakeWebServer:  # pragma: no cover - rigctld fails before web starts
            def __init__(self, _radio, _cfg):
                pass

            async def serve_forever(self, *, on_started=None):
                raise AssertionError("web must not start when rigctld fails hard")

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", PrivilegedRigctldServer),
            caplog.at_level(logging.ERROR, logger="rigplane.cli"),
        ):
            with pytest.raises(OSError) as exc_info:
                await _cmd_web(radio, args)

        assert exc_info.value.errno == errno.EACCES
        # ERROR-level log must surface the failure — no silent degrade.
        assert any(
            "rigctld" in rec.message.lower() and rec.levelno >= logging.ERROR
            for rec in caplog.records
        ), (
            "expected ERROR log for EACCES, got "
            f"{[(r.levelname, r.message) for r in caplog.records]}"
        )

    async def test_cli_web_rigctld_emfile_surfaces(self, caplog):
        """EMFILE (fd exhaustion) must NOT degrade silently — surfaces as error."""
        import errno
        import logging

        from rigplane.cli import _cmd_web

        radio = AsyncMock()
        radio.model = "IC-7610"

        class ExhaustedRigctldServer:
            def __init__(self, _radio, cfg, *, allow_not_ready=False):
                self.cfg = cfg

            async def start(self):
                raise OSError(errno.EMFILE, "Too many open files")

            async def stop(self):  # pragma: no cover - never called
                pass

        class FakeWebServer:  # pragma: no cover - rigctld fails before web starts
            def __init__(self, _radio, _cfg):
                pass

            async def serve_forever(self, *, on_started=None):
                raise AssertionError("web must not start when rigctld fails hard")

        p = _build_parser()
        args = p.parse_args(["--host", "1.2.3.4", "web"])

        with (
            patch("rigplane.web.server.WebServer", FakeWebServer),
            patch("rigplane.rigctld.server.RigctldServer", ExhaustedRigctldServer),
            caplog.at_level(logging.ERROR, logger="rigplane.cli"),
        ):
            with pytest.raises(OSError) as exc_info:
                await _cmd_web(radio, args)

        assert exc_info.value.errno == errno.EMFILE
        assert any(
            "rigctld" in rec.message.lower() and rec.levelno >= logging.ERROR
            for rec in caplog.records
        ), (
            "expected ERROR log for EMFILE, got "
            f"{[(r.levelname, r.message) for r in caplog.records]}"
        )


class TestBackendAwareDiscover:
    def test_discover_serial_exits_with_error(self, capsys):
        with patch("sys.argv", ["rigplane", "--backend", "serial", "discover"]):
            with patch(
                "rigplane.discovery.discover_lan_radios", AsyncMock(return_value=[])
            ):
                with patch(
                    "rigplane.discovery.discover_serial_radios",
                    AsyncMock(return_value=[]),
                ):
                    with pytest.raises(SystemExit) as exc_info:
                        main()
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "Scanning for radios" in captured.out
        assert "Icom radios" not in captured.out
        assert "serial" in captured.out.lower()

    def test_discover_serial_error_mentions_lan(self, capsys):
        with patch("sys.argv", ["rigplane", "--backend", "serial", "discover"]):
            with patch(
                "rigplane.discovery.discover_lan_radios", AsyncMock(return_value=[])
            ):
                with patch(
                    "rigplane.discovery.discover_serial_radios",
                    AsyncMock(return_value=[]),
                ):
                    with pytest.raises(SystemExit) as exc_info:
                        main()
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "Scanning for radios" in captured.out
        assert "Icom radios" not in captured.out
        assert "lan" in captured.out.lower()


class TestListAudioDevices:
    def test_list_audio_devices_missing_sounddevice(self, capsys):
        import builtins

        real_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "sounddevice":
                raise ImportError("No module named 'sounddevice'")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=mock_import):
            with patch("sys.argv", ["rigplane", "--list-audio-devices"]):
                with pytest.raises(SystemExit) as exc_info:
                    main()
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "sounddevice" in captured.err

    def test_list_audio_devices_plain_output(self, capsys):
        async def fake_list_cmd(args):
            print("2 audio device(s):")
            print("  [0] IC-7610 USB Audio  (in=1, out=1)")
            print("  [1] Built-in Mic  (in=1, out=0)")
            return 0

        with patch("rigplane.cli._cmd_list_audio_devices", side_effect=fake_list_cmd):
            with patch("sys.argv", ["rigplane", "--list-audio-devices"]):
                with pytest.raises(SystemExit) as exc_info:
                    main()
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert "IC-7610 USB Audio" in captured.out

    def test_list_audio_devices_json_flag_is_parser_reachable(self):
        captured: dict[str, object] = {}

        async def fake_list_cmd(args):
            captured["json"] = getattr(args, "json", False)
            return 0

        with patch("rigplane.cli._cmd_list_audio_devices", side_effect=fake_list_cmd):
            with patch("sys.argv", ["rigplane", "--list-audio-devices", "--json"]):
                with pytest.raises(SystemExit) as exc_info:
                    main()
        assert exc_info.value.code == 0
        assert captured["json"] is True

    def test_list_audio_devices_json_output(self, capsys):
        import asyncio
        import argparse as _ap
        import json as json_module
        from rigplane.cli import _cmd_list_audio_devices

        mock_sd = MagicMock()
        mock_sd.query_devices.return_value = [
            {
                "index": 0,
                "name": "IC-7610 USB Audio (hw:3,0)",
                "max_input_channels": 1,
                "max_output_channels": 1,
                "default_samplerate": 48000,
            },
        ]
        mock_sd.default = MagicMock()
        mock_sd.default.device = [-1, -1]

        test_args = _ap.Namespace(json=True)

        with patch.dict("sys.modules", {"sounddevice": mock_sd}):
            result = asyncio.run(_cmd_list_audio_devices(test_args))

        assert result == 0
        captured = capsys.readouterr()
        data = json_module.loads(captured.out.strip())
        assert data[0]["name"] == "IC-7610 USB Audio (hw:3,0)"
        assert data[0]["index"] == 0
        assert data[0]["platform_uid"] == "hw:3,0"


class TestCheckPortsAvailable:
    def test_free_port_does_not_raise(self):
        check_ports_available([("", 0)])

    def test_occupied_port_raises_runtime_error(self):
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(1)
            occupied_port = s.getsockname()[1]
            with pytest.raises(
                RuntimeError, match=f"Port {occupied_port} already in use"
            ):
                check_ports_available([("", occupied_port)])

    def test_error_message_includes_port_number(self):
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(1)
            port = s.getsockname()[1]
            try:
                check_ports_available([("", port)])
            except RuntimeError as exc:
                assert str(port) in str(exc)
            else:
                pytest.fail("Expected RuntimeError")

    def test_empty_list_does_not_raise(self):
        check_ports_available([])

    def test_error_message_names_lsof_remedy(self):
        """MOR-1437: the bind-failure message must be actionable."""
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(1)
            port = s.getsockname()[1]
            with pytest.raises(RuntimeError, match="lsof") as exc_info:
                check_ports_available([("", port)])
            assert f"lsof -i :{port}" in str(exc_info.value)

    def test_host_mismatched_probe_does_not_false_negative(self):
        """MOR-1437 R1: a probe must bind the SAME host as the real orphan,
        or a wildcard probe can succeed over a loopback-bound listener
        (measured on macOS) — the wildcard-vs-127.0.0.1 case that let a
        station instance connect to the radio in the pre-fix code.
        """
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            port = s.getsockname()[1]

            # Host-matched probe correctly detects the conflict.
            with pytest.raises(RuntimeError, match=f"Port {port} already in use"):
                check_ports_available([("127.0.0.1", port)])

    def test_web_command_preflight_blocks_on_occupied_port(self, capsys):
        """_run() exits 1 with error before connecting to radio when port is occupied."""
        import asyncio
        import socket

        from rigplane.cli import _run

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(1)
            occupied_port = s.getsockname()[1]

            args = _build_parser().parse_args(
                [
                    "--host",
                    "192.168.1.100",
                    "--model",
                    "IC-7610",
                    "web",
                    "--port",
                    str(occupied_port),
                ]
            )

            mock_radio = MagicMock()
            mock_radio.__aenter__ = AsyncMock(return_value=mock_radio)
            mock_radio.__aexit__ = AsyncMock(return_value=False)
            with patch("rigplane.cli.create_radio", return_value=mock_radio):
                result = asyncio.run(_run(args))

        # Radio should never have connected — port check exits before async with.
        mock_radio.__aenter__.assert_not_called()
        assert result == 1
        captured = capsys.readouterr()
        assert str(occupied_port) in captured.err

    def test_rigctld_preflight_blocks_on_occupied_port_default_flags(self, capsys):
        """MOR-1437: occupied rigctld port + default flags aborts before the
        radio connects — no serial open, no pollers, actionable error naming
        the lsof remedy.
        """
        import asyncio
        import socket

        from rigplane.cli import _run

        free_web_port = 0

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(1)
            occupied_rigctld_port = s.getsockname()[1]

            args = _build_parser().parse_args(
                [
                    "--host",
                    "1.2.3.4",
                    "--model",
                    "IC-7610",
                    "web",
                    "--port",
                    str(free_web_port),
                    "--rigctld-port",
                    str(occupied_rigctld_port),
                ]
            )

            mock_radio = MagicMock()
            mock_radio.__aenter__ = AsyncMock(return_value=mock_radio)
            mock_radio.__aexit__ = AsyncMock(return_value=False)
            with patch("rigplane.cli.create_radio", return_value=mock_radio):
                result = asyncio.run(_run(args))

        # No serial/LAN session and no pollers — radio never connected.
        mock_radio.__aenter__.assert_not_called()
        mock_radio.__aexit__.assert_not_called()
        assert result == 1
        captured = capsys.readouterr()
        assert str(occupied_rigctld_port) in captured.err
        assert "lsof" in captured.err.lower()

    def test_second_resident_start_refuses_before_radio_open(self, capsys, tmp_path):
        """MOR-3391: a second resident start for the same radio refuses with 1.

        The holder is a separate process, as in production. The guard is
        taken before the radio is constructed, the port preflight probes,
        or any listener binds — the fake radio is never created and the
        refusal message names the holding process's pid. The conftest
        fixture redirects the guard's default lock directory at this test's
        tmp dir, so the child and `_run` below share one lock file.
        """
        import asyncio
        import os
        import subprocess
        import sys

        from rigplane.cli import _run
        from rigplane.cli._instance_guard import radio_lock_identity

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web"]
        )
        identity = radio_lock_identity(
            LanBackendConfig(host="1.2.3.4", port=args.control_port)
        )
        child_script = (
            "import sys, time\n"
            "from rigplane.cli._instance_guard import acquire_resident_lock\n"
            "acquire_resident_lock(sys.argv[1], cache_dir=sys.argv[2])\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(
            os.environ,
            PYTHONPATH=src_dir + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", child_script, identity, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert holder.stdout is not None
        ready = holder.stdout.readline()
        assert ready.strip() == "READY", (
            f"holder child failed: {holder.stderr.read() if holder.stderr else ''}"
        )
        try:
            with (
                patch(
                    "rigplane.cli.create_radio",
                    side_effect=AssertionError("radio must not be created"),
                ),
                patch(
                    "rigplane.cli.check_ports_available",
                    side_effect=AssertionError("no listener probe may bind"),
                ),
            ):
                try:
                    result = asyncio.run(asyncio.wait_for(_run(args), timeout=10.0))
                except AssertionError:
                    pytest.fail("second resident start touched the radio or ports")
        finally:
            holder.kill()
            holder.wait(timeout=30)

        assert result == 1
        captured = capsys.readouterr()
        assert "already serving this radio" in captured.err
        assert str(holder.pid) in captured.err

    def test_second_resident_start_refuses_before_busy_hold_starts(
        self, capsys, tmp_path
    ):
        """MOR-3391 R4: a second resident start refuses before the busy-hold machinery starts.

        The guard in `_run` returns 1 before the radio is constructed, so
        the start-up busy-hold path (`_run_web_station_with_busy_hold`,
        which spawns the background connect task and serves not-ready) is
        never entered, `_cmd_web` never runs, and no listener binds. The
        holder is a separate process, as in production; the conftest
        fixture redirects the guard's default lock directory at this test's
        tmp dir, so the child and `_run` below share one lock file.
        """
        import asyncio
        import os
        import subprocess
        import sys

        from rigplane.cli import _run
        from rigplane.cli._instance_guard import radio_lock_identity

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web"]
        )
        identity = radio_lock_identity(
            LanBackendConfig(host="1.2.3.4", port=args.control_port)
        )
        child_script = (
            "import sys, time\n"
            "from rigplane.cli._instance_guard import acquire_resident_lock\n"
            "acquire_resident_lock(sys.argv[1], cache_dir=sys.argv[2])\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(
            os.environ,
            PYTHONPATH=src_dir + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", child_script, identity, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert holder.stdout is not None
        ready = holder.stdout.readline()
        assert ready.strip() == "READY", (
            f"holder child failed: {holder.stderr.read() if holder.stderr else ''}"
        )
        try:
            with (
                patch(
                    "rigplane.cli.create_radio",
                    side_effect=AssertionError("radio must not be created"),
                ),
                patch(
                    "rigplane.cli.check_ports_available",
                    side_effect=AssertionError("no listener probe may bind"),
                ),
                patch(
                    "rigplane.cli._run_web_station_with_busy_hold",
                    side_effect=AssertionError("busy-hold machinery must not start"),
                ),
                patch(
                    "rigplane.cli._cmd_web",
                    side_effect=AssertionError("_cmd_web must not run"),
                ),
            ):
                try:
                    result = asyncio.run(asyncio.wait_for(_run(args), timeout=10.0))
                except AssertionError as exc:
                    pytest.fail(f"second resident start went past the guard: {exc}")
        finally:
            holder.kill()
            holder.wait(timeout=30)

        assert result == 1
        captured = capsys.readouterr()
        assert "already serving this radio" in captured.err
        assert str(holder.pid) in captured.err

    @pytest.mark.parametrize(
        ("argv", "expect"),
        [
            pytest.param(
                ["--host", "1.2.3.4", "--model", "IC-7610", "web"],
                "resident-refused",
                id="web",
            ),
            pytest.param(
                ["--host", "1.2.3.4", "--model", "IC-7610", "station"],
                "resident-refused",
                id="station",
            ),
            pytest.param(
                ["--host", "1.2.3.4", "--model", "IC-7610", "serve"],
                "resident-refused",
                id="serve",
            ),
            pytest.param(
                ["--host", "1.2.3.4", "--model", "IC-7610", "status"],
                "one-shot-refused",
                id="one-shot-status",
            ),
            pytest.param(
                ["--backend", "rigctld", "--host", "127.0.0.1", "web"],
                "rigctld-passes",
                id="web-rigctld",
            ),
        ],
    )
    def test_run_guard_sits_behind_command_and_backend_filters(
        self, argv, expect, capsys, tmp_path
    ):
        """MOR-3431: `_run` guards every command on guarded backends.

        A child process holds the LAN lock for `--host 1.2.3.4` in the
        per-test lock dir (conftest isolation active). Resident starts for
        that radio refuse with 1 and the byte-identical resident message
        before the radio is constructed; the one-shot `status` for the same
        radio refuses with 1 and the one-shot message, also before
        `create_radio`; `web` on the rigctld backend passes the guard and
        reaches `create_radio` without creating a lock file. Mutations:
        (m1) restoring the `args.command in RESIDENT_COMMANDS` filter on
        the lock call site makes the one-shot row reach `create_radio`
        instead of refusing; (m2, reviewer's) closing the lock right after
        `create_radio(config)` for non-resident commands keeps the
        `create_radio`-time probe refused but lets the in-command probe in
        (pinned by `test_one_shot_holds_lock_for_its_run`); (m3) printing
        the resident message for one-shot commands fails the one-shot
        exact-message assertion below.
        """
        import asyncio
        import os
        import subprocess
        import sys

        from rigplane.cli import _run
        from rigplane.cli._instance_guard import radio_lock_identity

        lan_args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web"]
        )
        identity = radio_lock_identity(
            LanBackendConfig(host="1.2.3.4", port=lan_args.control_port)
        )
        child_script = (
            "import sys, time\n"
            "from rigplane.cli._instance_guard import acquire_resident_lock\n"
            "acquire_resident_lock(sys.argv[1], cache_dir=sys.argv[2])\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(
            os.environ,
            PYTHONPATH=src_dir + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", child_script, identity, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert holder.stdout is not None
        ready = holder.stdout.readline()
        assert ready.strip() == "READY", (
            f"holder child failed: {holder.stderr.read() if holder.stderr else ''}"
        )
        try:
            args = _build_parser().parse_args(argv)
            if expect in ("resident-refused", "one-shot-refused"):
                with patch("rigplane.cli.create_radio") as mock_create:
                    result = asyncio.run(asyncio.wait_for(_run(args), timeout=10.0))
                assert result == 1
                mock_create.assert_not_called()
                captured = capsys.readouterr()
                if expect == "resident-refused":
                    assert captured.err.strip() == (
                        f"Error: another rigplane process (pid {holder.pid}) "
                        "is already serving this radio on this computer; "
                        "stop it first"
                    )
                else:
                    assert captured.err.strip() == (
                        f"Error: another rigplane process (pid {holder.pid}) "
                        "is already using this radio on this computer; a "
                        "second login from this computer makes the radio drop "
                        "that process's session. Send commands to the running "
                        "server instead (its HTTP API or rigctld; for a "
                        "readiness check, GET /readyz), or stop it first."
                    )
            else:
                locks_dir = tmp_path / "locks"
                before = set(locks_dir.glob("*.lock")) if locks_dir.is_dir() else set()
                with patch(
                    "rigplane.cli.create_radio",
                    side_effect=RuntimeError("guard-passed-marker"),
                ):
                    with pytest.raises(RuntimeError, match="guard-passed-marker"):
                        asyncio.run(asyncio.wait_for(_run(args), timeout=10.0))
                if expect == "rigctld-passes":
                    after = (
                        set(locks_dir.glob("*.lock")) if locks_dir.is_dir() else set()
                    )
                    assert after == before
        finally:
            holder.kill()
            holder.wait(timeout=30)

    def test_one_shot_holds_lock_for_its_run(self, capsys, tmp_path):
        """MOR-3431: a one-shot command with no holder takes the lock for its run.

        The lock is probed twice from child processes calling
        `acquire_resident_lock` on the same identity: once from inside the
        patched `create_radio`, and once from inside the patched command
        step (`_cmd_status`) via a hand-written fake radio usable as
        `async with` on the status path. Both probes must print REFUSED —
        the lock is held for the life of the process, exactly as for
        resident commands, so a resident start for the same radio during
        the run refuses too. Reuses the subprocess holder pattern above,
        inverted: here the child probes while the test process holds.
        Mutation (m2, reviewer's): closing the lock right after
        `create_radio(config)` for non-resident commands keeps the first
        probe REFUSED but lets the in-command probe acquire it, printing
        ACQUIRED instead of REFUSED.
        """
        import asyncio
        import os
        import subprocess
        import sys

        from rigplane.cli import _run
        from rigplane.cli._instance_guard import radio_lock_identity

        class _OneShotStatusRadio:
            """Minimal hand-written fake radio for the status path."""

            capabilities: set[str] = set()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get_freq(self) -> int:
                return 14_074_000

            async def get_mode(self) -> tuple[str, None]:
                return ("USB", None)

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "status"]
        )
        identity = radio_lock_identity(
            LanBackendConfig(host="1.2.3.4", port=args.control_port)
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(
            os.environ,
            PYTHONPATH=src_dir + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        probe_script = (
            "import sys\n"
            "from rigplane.cli._instance_guard import (\n"
            "    ResidentAlreadyRunningError,\n"
            "    acquire_resident_lock,\n"
            ")\n"
            "try:\n"
            "    acquire_resident_lock(sys.argv[1], cache_dir=sys.argv[2])\n"
            "except ResidentAlreadyRunningError:\n"
            "    print('REFUSED', flush=True)\n"
            "else:\n"
            "    print('ACQUIRED', flush=True)\n"
        )

        def _run_probe(where: str) -> None:
            probe = subprocess.Popen(
                [sys.executable, "-c", probe_script, identity, str(tmp_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            assert probe.stdout is not None
            verdict = probe.stdout.readline().strip()
            probe.wait(timeout=30)
            assert verdict == "REFUSED", (
                f"rival probe {where} acquired the lock during a one-shot run: "
                f"{probe.stderr.read() if probe.stderr else ''}"
            )

        create_verdicts: list[str] = []
        command_verdicts: list[str] = []

        def _create_while_probed(config):
            _run_probe("inside create_radio")
            create_verdicts.append("REFUSED")
            return _OneShotStatusRadio()

        async def _cmd_status_while_probed(radio, cmd_args):
            _run_probe("inside the command step")
            command_verdicts.append("REFUSED")
            return 0

        with (
            patch("rigplane.cli.create_radio", side_effect=_create_while_probed),
            patch("rigplane.cli._cmd_status", side_effect=_cmd_status_while_probed),
        ):
            result = asyncio.run(asyncio.wait_for(_run(args), timeout=30.0))
        assert result == 0
        assert create_verdicts == ["REFUSED"]
        assert command_verdicts == ["REFUSED"]

    def test_one_shot_serial_refuses_while_holder_serves_port(self, capsys, tmp_path):
        """MOR-3431: a one-shot command refuses while another process holds the serial lock.

        The child holds the serial identity for `--serial-port <tmp path>`
        in the per-test lock dir; one-shot `status` for that port refuses
        with 1 and the serial one-shot message before `create_radio` — the
        serial reason (the port cannot be shared between two processes),
        never the LAN login reason. Serial is guarded by reasoning — two
        processes interleaving CI-V on one port would corrupt each other's
        exchanges — not by bench evidence.
        """
        import asyncio
        import os
        import subprocess
        import sys

        from rigplane.cli import _run
        from rigplane.cli._instance_guard import radio_lock_identity

        device = tmp_path / "tty-fake"
        device.write_bytes(b"")
        args = _build_parser().parse_args(
            ["--serial-port", str(device), "--model", "IC-7300", "status"]
        )
        identity = radio_lock_identity(SerialBackendConfig(device=str(device)))
        child_script = (
            "import sys, time\n"
            "from rigplane.cli._instance_guard import acquire_resident_lock\n"
            "acquire_resident_lock(sys.argv[1], cache_dir=sys.argv[2])\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(
            os.environ,
            PYTHONPATH=src_dir + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", child_script, identity, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert holder.stdout is not None
        ready = holder.stdout.readline()
        assert ready.strip() == "READY", (
            f"holder child failed: {holder.stderr.read() if holder.stderr else ''}"
        )
        try:
            with patch("rigplane.cli.create_radio") as mock_create:
                result = asyncio.run(asyncio.wait_for(_run(args), timeout=10.0))
            assert result == 1
            mock_create.assert_not_called()
            captured = capsys.readouterr()
            assert captured.err.strip() == (
                f"Error: another rigplane process (pid {holder.pid}) "
                "is already using this radio on this computer; the "
                "radio's serial port cannot be shared safely between two "
                "processes. Send commands to the running "
                "server instead (its HTTP API or rigctld; for a "
                "readiness check, GET /readyz), or stop it first."
            )
            assert "login" not in captured.err
        finally:
            holder.kill()
            holder.wait(timeout=30)

    def test_default_location_holder_does_not_block_isolated_run(
        self, capsys, tmp_path, monkeypatch
    ):
        """MOR-3391 R2/B1, R3: a default-location holder does not refuse this run.

        The conftest fixture redirects the guard's default lock directory at
        a per-test tmp dir, so a foreign holder in the default location must
        not refuse this run: `_run` proceeds past the guard to radio
        construction (probed here by a `create_radio` that raises). The
        holder takes the lock through the default code path (no `cache_dir`),
        with the default-directory seam pointed at a second tmp dir — so no
        test touches the real user cache.
        """
        import asyncio
        import os
        import subprocess
        import sys

        from rigplane.cli import _run
        from rigplane.cli import _instance_guard as _guard
        from rigplane.cli._instance_guard import radio_lock_identity

        fake_default = tmp_path / "fake-default-cache"
        monkeypatch.setattr(_guard, "_default_lock_dir", lambda: fake_default)
        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web"]
        )
        identity = radio_lock_identity(
            LanBackendConfig(host="1.2.3.4", port=args.control_port)
        )
        child_script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from rigplane.cli import _instance_guard as g\n"
            "g._default_lock_dir = lambda: Path(sys.argv[2])\n"
            "g.acquire_resident_lock(sys.argv[1])\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(
            os.environ,
            PYTHONPATH=src_dir + os.pathsep + os.environ.get("PYTHONPATH", ""),
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", child_script, identity, str(fake_default)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert holder.stdout is not None
        ready = holder.stdout.readline()
        assert ready.strip() == "READY", (
            f"holder child failed: {holder.stderr.read() if holder.stderr else ''}"
        )
        # The isolated run under test keeps the conftest redirect.
        monkeypatch.setattr(_guard, "_default_lock_dir", lambda: tmp_path)
        try:
            with patch(
                "rigplane.cli.create_radio",
                side_effect=RuntimeError("guard-passed"),
            ):
                with pytest.raises(RuntimeError, match="guard-passed"):
                    asyncio.run(asyncio.wait_for(_run(args), timeout=10.0))
        finally:
            holder.kill()
            holder.wait(timeout=30)


class TestProductionManagedTxComposition:
    class _Radio:
        capabilities: set[str] = set()

        def __init__(self) -> None:
            self.entered = False
            self._managed_tx_composition = None

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, *_args):
            return False

        async def actuate(self, _token, _operation, *, is_current):
            from rigplane.runtime.managed_tx_state import ActuationResult

            return (
                ActuationResult.ACCEPTED if is_current() else ActuationResult.REJECTED
            )

        async def set_ptt(self, _on: bool) -> None:
            raise AssertionError("raw PTT must be replaced before connect")

        def install_managed_tx_composition(self, composition) -> None:
            self._managed_tx_composition = composition

    @pytest.mark.asyncio
    async def test_web_passes_the_exact_preconnect_composition_to_cmd_web(self) -> None:
        from rigplane.cli import _run

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web", "--no-rigctld"]
        )
        radio = self._Radio()
        listening_factory = MagicMock()
        with (
            patch("rigplane.cli.create_radio", return_value=radio),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli._cmd_web", new_callable=AsyncMock) as command,
        ):
            command.return_value = 0
            result = await _run(args, listening_pipeline_factory=listening_factory)

        assert result == 0
        assert radio.entered
        composition = radio._managed_tx_composition
        assert composition is not None
        backstop = command.await_args.kwargs["shutdown_backstop"]
        assert isinstance(backstop, _ShutdownBackstop)
        command.assert_awaited_once_with(
            radio,
            args,
            managed_tx_composition=composition,
            shutdown_backstop=backstop,
            listening_pipeline_factory=listening_factory,
            voice_demodulator_factory=None,
        )

    @pytest.mark.asyncio
    async def test_install_failure_closes_candidate_before_radio_connect(
        self, capsys
    ) -> None:
        from rigplane.cli import _run

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web", "--no-rigctld"]
        )
        radio = self._Radio()
        candidate = MagicMock()
        candidate.shutdown = AsyncMock()

        def fail_install(_composition) -> None:
            raise RuntimeError("identity install failed")

        radio.install_managed_tx_composition = fail_install  # type: ignore[method-assign]
        with (
            patch("rigplane.cli.create_radio", return_value=radio),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli.ManagedTxComposition", return_value=candidate),
        ):
            result = await _run(args)

        assert result == 1
        assert not radio.entered
        candidate.shutdown.assert_awaited_once()
        assert "managed TX composition unavailable" in capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_cli_is_sole_ordered_joinable_shutdown_owner(self) -> None:
        import asyncio

        from rigplane.cli import _ManagedTxRadioSession

        events: list[str] = []
        started, release = asyncio.Event(), asyncio.Event()
        radio = MagicMock()

        async def exit_radio(*_args):
            events.append("radio-exit")
            return False

        async def shutdown(_termination):
            events.append("tx-start")
            started.set()
            await release.wait()
            events.append("tx-stop")

        radio.__aexit__ = AsyncMock(side_effect=exit_radio)
        candidate = MagicMock()
        candidate.shutdown = AsyncMock(side_effect=shutdown)
        session = _ManagedTxRadioSession(radio, candidate)

        cancelled = asyncio.create_task(session.shutdown())
        await started.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        joining = asyncio.create_task(session.shutdown())
        exiting = asyncio.create_task(session.__aexit__(None, None, None))
        await asyncio.sleep(0)
        assert not joining.done() and not exiting.done()
        shared = session._shutdown_task
        assert shared is not None and session._shutdown_task is shared
        radio.__aexit__.assert_not_awaited()

        release.set()
        await asyncio.gather(joining, exiting)
        await session.shutdown()

        assert events == ["tx-start", "tx-stop", "radio-exit"]
        candidate.shutdown.assert_awaited_once()
        radio.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cli_shutdowns_once_when_radio_enter_fails(self) -> None:
        from rigplane.cli import _run

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web", "--no-rigctld"]
        )
        radio = self._Radio()
        radio.__aenter__ = AsyncMock(side_effect=RuntimeError("connect failed"))  # type: ignore[method-assign]
        radio.__aexit__ = AsyncMock(return_value=False)  # type: ignore[method-assign]
        candidate = create_autospec(ManagedTxComposition, instance=True)
        with (
            patch("rigplane.cli.create_radio", return_value=radio),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli.ManagedTxComposition", return_value=candidate),
        ):
            assert await _run(args) == 1

        candidate.shutdown.assert_awaited_once()
        radio.__aexit__.assert_not_awaited()


class _BusyHoldRadio:
    """A first connect that parks in the start-up busy hold until granted."""

    backend_id = "rigplane"
    model = "FAKE-BUSY-CLI"
    capabilities: set[str] = set()

    def __init__(self) -> None:
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        # Production ``CoreRadio.connect`` reports CHECKING before the
        # lifecycle's first attempt, so a busy hold always reads CHECKING
        # here until the grant lands.
        self.connection_identity: Any = RadioIdentity(
            status=RadioIdentityStatus.CHECKING,
            expected_model="FAKE-BUSY-CLI",
        )
        self.startup_busy_hold_event: Any = None
        self._grant: Any = None
        self.fail_with: BaseException | None = None
        self.enter_calls = 0
        self.enter_cancelled = False
        self.exits: list[tuple[Any, ...]] = []
        self.events: list[str] = []
        self._managed_tx_composition = None

    def install_managed_tx_composition(self, composition: Any) -> None:
        self._managed_tx_composition = composition

    async def actuate(self, _token: Any, _operation: Any, *, is_current: Any) -> Any:
        from rigplane.runtime.managed_tx_state import ActuationResult

        return ActuationResult.ACCEPTED if is_current() else ActuationResult.REJECTED

    async def set_ptt(self, _on: bool) -> None:
        raise AssertionError("raw PTT must be replaced before connect")

    async def __aenter__(self) -> "_BusyHoldRadio":
        import asyncio

        self.enter_calls += 1
        self.events.append("enter-start")
        try:
            await self._grant.wait()
        except asyncio.CancelledError:
            self.enter_cancelled = True
            raise
        self.startup_busy_hold_event.clear()
        if self.fail_with is not None:
            raise self.fail_with
        self.connected = True
        self.control_connected = True
        self.radio_ready = True
        self.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.VERIFIED,
            expected_model="FAKE-BUSY-CLI",
            answered_model="FAKE-BUSY-CLI",
        )
        self.events.append("enter-done")
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        self.exits.append(exc)
        self.events.append("radio-exit")
        return False


class _BusyHoldWebServer:
    """Stand-in for WebServer: records serve/finish without binding."""

    instances: list["_BusyHoldWebServer"] = []

    def __init__(self, radio: Any, _config: Any) -> None:
        self._radio = radio
        self.events: list[str] = []
        self._runtime_rigctld_addr: str | None = None
        self._runtime_last_error: str | None = None
        self._runtime_log_path: str | None = None
        self.command_state_store = MagicMock(
            provider_generation=3,
            begin_provider_generation=MagicMock(return_value=4),
        )
        self.command_queue = MagicMock()
        self.command_service = MagicMock()
        self._production_managed_tx_port: Any = None
        self.finish_calls = 0
        self._serve_done: Any = None
        type(self).instances.append(self)

    async def start_audio_bridge(self, **_kwargs: Any) -> None:
        from rigplane.audio.bridge import LoopbackNotFoundError

        raise LoopbackNotFoundError("no loopback in the busy-hold rows")

    def defer_audio_bridge_start(self, **_kwargs: Any) -> None:
        self.events.append("bridge-deferred")

    def attach_rigctl_channel(self, open_channel: Any) -> None:
        self.rigctl_channel = open_channel

    async def serve_forever(self, **kwargs: Any) -> None:
        import asyncio

        self.events.append("serve-start")
        assert callable(kwargs.get("on_started"))
        kwargs["on_started"]()
        if self._serve_done is None:
            self._serve_done = asyncio.Event()
        try:
            await self._serve_done.wait()
        except asyncio.CancelledError:
            self.events.append("serve-cancelled")
            raise
        self.events.append("serve-returned")

    async def finish_startup_busy_hold(self) -> None:
        self.finish_calls += 1
        self.events.append("finish")


class _BridgeRecordingWebServer(_BusyHoldWebServer):
    """``_BusyHoldWebServer`` plus the eager bridge attempt (MOR-2922).

    Records ``bridge-started`` next to ``bridge-deferred`` so a test can
    tell the eager auto-start from the deferred arming apart; the eager
    start still raises the busy-hold fake's ``LoopbackNotFoundError``,
    which the CLI's auto path degrades from gracefully.
    """

    async def start_audio_bridge(self, **kwargs: Any) -> str:
        self.events.append("bridge-started")
        return await super().start_audio_bridge(**kwargs)

    async def serve_forever(self, **kwargs: Any) -> None:
        import asyncio

        kwargs["on_started"]()
        raise asyncio.CancelledError


def _busy_hold_composition() -> Any:
    composition = create_autospec(ManagedTxComposition, instance=True)
    composition.bind_state_store = AsyncMock()
    composition.authority = MagicMock()
    return composition


class TestStartupBusyHoldOrdering:
    """MOR-3391 part 2: web/station serves not-ready during a busy hold."""

    # MOR-5599: hang guard for startup work, not a speed assertion.
    STARTUP_TIMEOUT = 10.0

    async def _await_startup(
        self, condition: Any, awaited: str, radio: _BusyHoldRadio | None = None
    ) -> None:
        import time

        started = time.monotonic()  # real-time: measure startup wait duration
        try:
            await await_until(condition, timeout=self.STARTUP_TIMEOUT)
        except AssertionError as exc:
            now = time.monotonic()  # real-time: measure startup wait duration
            elapsed = now - started
            instances = _BusyHoldWebServer.instances
            events = repr(instances[-1].events) if instances else "no server created"
            radio_state = (
                f", radio.enter_calls={radio.enter_calls}" if radio is not None else ""
            )
            raise AssertionError(
                f"waiting for {awaited} took {elapsed:.2f}s "
                f"(bound {self.STARTUP_TIMEOUT}s); server events: {events}"
                f"{radio_state}"
            ) from exc

    @staticmethod
    def _args(*extra: str) -> Any:
        return _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web", "--no-rigctld", *extra]
        )

    @staticmethod
    def _patches(radio: _BusyHoldRadio, composition: Any) -> Any:
        import asyncio

        radio.startup_busy_hold_event = asyncio.Event()
        radio._grant = asyncio.Event()
        return (
            patch("rigplane.cli.create_radio", return_value=radio),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli.ManagedTxComposition", return_value=composition),
            patch("rigplane.web.server.WebServer", _BusyHoldWebServer),
        )

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_normal_first_connect_is_awaited_before_cmd_web(
        self, virtual_clock: VirtualClock
    ) -> None:
        """Without a busy hold the first connect still completes first."""

        import asyncio

        from rigplane.cli import _run

        radio = _BusyHoldRadio()
        composition = _busy_hold_composition()
        _BusyHoldWebServer.instances.clear()
        args = self._args()
        p1, p2, p3, p4 = self._patches(radio, composition)
        with p1, p2, p3, p4:
            run_task = asyncio.ensure_future(_run(args))
            await self._await_startup(
                lambda: radio.enter_calls == 1, "radio enter", radio
            )
            await virtual_clock.elapse(0.2)
            assert _BusyHoldWebServer.instances == []
            radio._grant.set()
            await await_until(
                lambda: (
                    bool(_BusyHoldWebServer.instances)
                    and "serve-start" in _BusyHoldWebServer.instances[-1].events
                ),
                timeout=5.0,
            )
            server = _BusyHoldWebServer.instances[-1]
            server._serve_done.set()
            result = await run_task

        assert result == 0
        assert radio.events == ["enter-start", "enter-done", "radio-exit"]
        assert server.events[0] == "serve-start"
        assert server.finish_calls == 0
        composition.transport_ready.assert_awaited_once_with(radio)
        assert len(radio.exits) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("command", ["web", "station"])
    @pytest.mark.parametrize("busy", [False, True], ids=["immediate", "busy-hold"])
    async def test_listening_pipeline_factory_reaches_cmd_web(
        self, command: str, busy: bool
    ) -> None:
        """The injected provider survives BOTH start-up orderings.

        CoreRadio exposes ``startup_busy_hold_event`` even when the first
        connect completes immediately, so ``_run`` always routes through
        ``_run_web_station_with_busy_hold``; the factory must reach
        ``_cmd_web`` on the immediate branch and on the busy-hold branch
        alike, for ``web`` and ``station``.
        """

        import asyncio

        from rigplane.cli import _run

        radio = _BusyHoldRadio()
        composition = _busy_hold_composition()
        argv = ["--host", "1.2.3.4", "--model", "IC-7610", command]
        if command == "web":
            argv.append("--no-rigctld")
        args = _build_parser().parse_args(argv)
        factory = MagicMock(name="listening_pipeline_factory")
        p1, p2, p3, p4 = self._patches(radio, composition)
        with (
            p1,
            p2,
            p3,
            p4,
            patch("rigplane.cli._cmd_web", new_callable=AsyncMock) as cmd_web,
        ):
            cmd_web.return_value = 0
            if busy:
                radio.startup_busy_hold_event.set()
            else:
                radio._grant.set()
            result = await asyncio.wait_for(
                _run(args, listening_pipeline_factory=factory), timeout=10.0
            )

        assert result == 0
        cmd_web.assert_awaited_once()
        kwargs = cmd_web.await_args.kwargs
        assert kwargs["listening_pipeline_factory"] is factory
        if busy:
            assert isinstance(kwargs["startup_enter"], asyncio.Task)
            assert radio.enter_cancelled is True
        else:
            assert "startup_enter" not in kwargs
            composition.transport_ready.assert_awaited_once_with(radio)
        assert len(radio.exits) == 1

    @pytest.mark.asyncio
    async def test_busy_first_connect_starts_cmd_web_before_the_grant(self) -> None:
        """A busy first connect lets _cmd_web start while it keeps running."""

        import asyncio

        from rigplane.cli import _run

        radio = _BusyHoldRadio()
        composition = _busy_hold_composition()
        _BusyHoldWebServer.instances.clear()
        args = self._args()
        p1, p2, p3, p4 = self._patches(radio, composition)
        with p1, p2, p3, p4:
            radio.startup_busy_hold_event.set()
            run_task = asyncio.ensure_future(_run(args))
            try:
                await self._await_startup(
                    lambda: (
                        bool(_BusyHoldWebServer.instances)
                        and "serve-start" in _BusyHoldWebServer.instances[-1].events
                    ),
                    "serve start",
                    radio,
                )
            except (asyncio.TimeoutError, TimeoutError, AssertionError) as exc:
                # MOR-3938: await_until names its expiry with an
                # AssertionError; a stalled startup must still cancel the
                # run task instead of leaking it.
                run_task.cancel()
                pytest.fail(f"serve did not start while the connect held busy: {exc}")
            server = _BusyHoldWebServer.instances[-1]
            assert not radio._grant.is_set()
            assert radio.connected is False
            assert server.finish_calls == 0

            radio._grant.set()
            await await_until(lambda: server.finish_calls == 1, timeout=5.0)
            composition.transport_ready.assert_awaited_once_with(radio)
            server._serve_done.set()
            result = await asyncio.wait_for(run_task, timeout=10.0)

        assert result == 0
        assert len(radio.exits) == 1

    @pytest.mark.asyncio
    async def test_busy_hold_give_up_returns_one_closes_and_exits(
        self, capsys: Any
    ) -> None:
        """The live-holder give-up ends like today's failure: same text, rc 1."""

        import asyncio

        from rigplane.cli import _run
        from rigplane.core.exceptions import ConnectionError as RigplaneConnectionError
        from rigplane.rigctld.server import RigctldServer
        from rigplane.runtime._control_phase import _session_reject_hint

        radio = _BusyHoldRadio()
        composition = _busy_hold_composition()
        _BusyHoldWebServer.instances.clear()
        rigctld_port = 0
        bound_rigctld_port = 0
        start_rigctld = RigctldServer.start

        async def start_and_record_port(candidate: RigctldServer) -> None:
            nonlocal bound_rigctld_port
            await start_rigctld(candidate)
            assert candidate._server is not None
            bound_rigctld_port = candidate._server.sockets[0].getsockname()[1]

        args = _build_parser().parse_args(
            [
                "--host",
                "1.2.3.4",
                "--model",
                "IC-7610",
                "web",
                "--managed",
                "--port",
                "0",
                "--rigctld-port",
                str(rigctld_port),
            ]
        )
        p1, p2, p3, p4 = self._patches(radio, composition)
        with (
            p1,
            p2,
            p3,
            p4,
            patch.object(RigctldServer, "start", start_and_record_port),
        ):
            radio.startup_busy_hold_event.set()
            radio.fail_with = RigplaneConnectionError(
                "radio busy: another client holds the session. "
                f"{_session_reject_hint(0xFFFFFFFF)}"
            )
            run_task = asyncio.ensure_future(_run(args))
            try:
                await self._await_startup(
                    lambda: (
                        bool(_BusyHoldWebServer.instances)
                        and "serve-start" in _BusyHoldWebServer.instances[-1].events
                    ),
                    "serve start",
                    radio,
                )
            except (asyncio.TimeoutError, TimeoutError, AssertionError) as exc:
                # MOR-3938: await_until names its expiry with an
                # AssertionError; a stalled startup must still cancel the
                # run task instead of leaking it.
                run_task.cancel()
                pytest.fail(f"serve did not start while the connect held busy: {exc}")
            server = _BusyHoldWebServer.instances[-1]
            rigctld_addr = server._runtime_rigctld_addr
            assert rigctld_addr is not None and rigctld_addr.startswith("127.0.0.1:")
            radio._grant.set()
            result = await asyncio.wait_for(run_task, timeout=10.0)

        assert result == 1
        err = capsys.readouterr().err
        assert "Error: radio busy: another client holds the session" in err
        assert "from this computer" in err
        assert "One RigPlane server per radio" in err
        assert "serve-cancelled" in server.events
        composition.transport_ready.assert_not_awaited()
        assert len(radio.exits) == 1
        assert rigctld_addr == f"127.0.0.1:{rigctld_port}"
        # Runtime metadata keeps the configured port (0); probe the socket's
        # actual port so this still detects a listener leaked by shutdown.
        assert bound_rigctld_port > 0
        with pytest.raises(ConnectionRefusedError):
            await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", bound_rigctld_port), timeout=5.0
            )

    @pytest.mark.asyncio
    async def test_shutdown_during_busy_hold_cancels_connect_and_exits_radio(
        self,
    ) -> None:
        """Ctrl-C during the hold cancels the connect but still exits."""

        import asyncio

        from rigplane.cli import _run

        radio = _BusyHoldRadio()
        composition = _busy_hold_composition()
        _BusyHoldWebServer.instances.clear()
        args = self._args()
        p1, p2, p3, p4 = self._patches(radio, composition)
        with p1, p2, p3, p4:
            radio.startup_busy_hold_event.set()
            run_task = asyncio.ensure_future(_run(args))
            try:
                await self._await_startup(
                    lambda: (
                        bool(_BusyHoldWebServer.instances)
                        and "serve-start" in _BusyHoldWebServer.instances[-1].events
                    ),
                    "serve start",
                    radio,
                )
            except (asyncio.TimeoutError, TimeoutError, AssertionError) as exc:
                # MOR-3938: await_until names its expiry with an
                # AssertionError; a stalled startup must still cancel the
                # run task instead of leaking it.
                run_task.cancel()
                pytest.fail(f"serve did not start while the connect held busy: {exc}")
            run_task.cancel()
            result = await asyncio.wait_for(run_task, timeout=10.0)

        assert result == 0
        assert radio.enter_cancelled is True
        assert len(radio.exits) == 1
        composition.transport_ready.assert_not_awaited()


class _NoPortRadio:
    """A not-connected radio with NO identity hold (the MOR-2922 shape).

    MOR-2876's no-port start: the serial port cannot be opened, the
    watchdog keeps retrying it, and the connect-time identity read never
    ran — so ``serial_identity_hold`` is ``None`` while ``connected`` is
    False.
    """

    model = "IC-7610"
    connected = False


class TestWebBridgeAutoDeferUntilConnected:
    """MOR-2922: ``--bridge=auto`` waits out a not-connected radio."""

    @staticmethod
    def _args(*extra: str) -> Any:
        return _build_parser().parse_args(
            [
                "--host",
                "1.2.3.4",
                "--model",
                "IC-7610",
                "web",
                "--no-rigctld",
                *extra,
            ]
        )

    @pytest.mark.asyncio
    async def test_auto_bridge_defers_when_the_radio_is_not_connected(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The no-port start defers the auto bridge instead of failing it."""

        from rigplane.cli import _cmd_web

        radio = _NoPortRadio()
        _BridgeRecordingWebServer.instances.clear()
        with (
            patch("rigplane.web.server.WebServer", _BridgeRecordingWebServer),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
            caplog.at_level(logging.WARNING),
        ):
            rc = await _cmd_web(radio, self._args())

        assert rc == 0
        server = _BridgeRecordingWebServer.instances[-1]
        assert "bridge-deferred" in server.events
        assert "bridge-started" not in server.events
        assert any(
            record.name == "rigplane.cli"
            and "audio bridge auto-start deferred" in record.getMessage()
            for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_auto_bridge_still_starts_eagerly_when_connected(self) -> None:
        """A connected radio with no hold keeps today's eager auto-start."""

        from rigplane.cli import _cmd_web

        radio = _NoPortRadio()
        radio.connected = True
        _BridgeRecordingWebServer.instances.clear()
        with (
            patch("rigplane.web.server.WebServer", _BridgeRecordingWebServer),
            patch("rigplane.cli._detect_loopback_hint", return_value=None),
        ):
            rc = await _cmd_web(radio, self._args())

        assert rc == 0
        server = _BridgeRecordingWebServer.instances[-1]
        assert "bridge-started" in server.events
        assert "bridge-deferred" not in server.events


class _GrantGatedLifecycleMechanism:
    """Scripted first connect: one busy reject, then a grant-gated attempt.

    The first attempt busy-rejects so a real lifecycle enters its
    start-up hold; the next attempt parks until the test grants it, the
    way a held session waits for release. With ``busy_first=False`` the
    first attempt connects at once (the control: a normal start).
    """

    def __init__(self, *, busy_first: bool) -> None:
        self._busy_first = busy_first
        self.connect_calls = 0
        self.release_calls = 0
        self.grant: Any = None

    async def connect_attempt(self) -> Any:
        from rigplane.runtime.session_lifecycle import (
            AttemptOutcome,
            AttemptResult,
        )

        self.connect_calls += 1
        if self._busy_first and self.connect_calls == 1:
            return AttemptResult(AttemptOutcome.SESSION_BUSY_REJECT)
        await self.grant.wait()
        return AttemptResult(AttemptOutcome.CONNECTED)

    async def release(self) -> None:
        self.release_calls += 1


class _LifecycleBusyHoldRadio:
    """A busy-hold radio whose hold is a real lifecycle mid-loop.

    The public busy surface delegates to the lifecycle and the session
    enter drives ``lifecycle.connect()`` — so an operator ``disconnect()``
    during the hold cancels the background enter exactly the way the
    production ``CoreRadio`` does (MOR-3391 round 4 probe shape).
    """

    backend_id = "rigplane"
    model = "FAKE-LIFECYCLE-CLI"
    capabilities: set[str] = set()

    def __init__(self, lifecycle: Any, mech: _GrantGatedLifecycleMechanism) -> None:
        import asyncio

        self._lifecycle = lifecycle
        self._mech = mech
        self.connected = False
        self.control_connected = False
        self.radio_ready = False
        # Production ``CoreRadio.connect`` reports CHECKING before the
        # lifecycle's first attempt, so a busy hold always reads CHECKING
        # here until the grant lands.
        self.connection_identity: Any = RadioIdentity(
            status=RadioIdentityStatus.CHECKING,
            expected_model="FAKE-LIFECYCLE-CLI",
        )
        self._grant = asyncio.Event()
        mech.grant = self._grant
        self.enter_calls = 0
        self.exits: list[tuple[Any, ...]] = []
        self.events: list[str] = []
        self._managed_tx_composition = None

    @property
    def startup_busy_hold_event(self) -> Any:
        return self._lifecycle.startup_busy_hold_event

    @property
    def startup_busy_hold_retry_in_seconds(self) -> Any:
        return self._lifecycle.startup_busy_hold_retry_in_seconds

    def install_managed_tx_composition(self, composition: Any) -> None:
        self._managed_tx_composition = composition

    async def actuate(self, _token: Any, _operation: Any, *, is_current: Any) -> Any:
        from rigplane.runtime.managed_tx_state import ActuationResult

        return ActuationResult.ACCEPTED if is_current() else ActuationResult.REJECTED

    async def set_ptt(self, _on: bool) -> None:
        raise AssertionError("raw PTT must be replaced before connect")

    async def disconnect(self) -> None:
        """Operator disconnect: the owner-level teardown path."""

        await self._lifecycle.disconnect()

    async def __aenter__(self) -> "_LifecycleBusyHoldRadio":
        self.enter_calls += 1
        self.events.append("enter-start")
        await self._lifecycle.connect()
        self.connected = True
        self.control_connected = True
        self.radio_ready = True
        self.connection_identity = RadioIdentity(
            status=RadioIdentityStatus.VERIFIED,
            expected_model="FAKE-LIFECYCLE-CLI",
            answered_model="FAKE-LIFECYCLE-CLI",
        )
        self.events.append("enter-done")
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        self.exits.append(exc)
        self.events.append("radio-exit")
        return False


class TestDisconnectDuringStartupBusyHold:
    """MOR-3391 round 4 (BL-1): an operator disconnect during the hold.

    Disconnecting while the first connect waits out a busy reject must
    keep serving — the same as a disconnect after a normal start — and
    only an intentional shutdown ends the process (rc 0, radio exit once).
    """

    @staticmethod
    def _args() -> Any:
        return _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web", "--no-rigctld"]
        )

    @staticmethod
    def _make(*, busy_first: bool) -> tuple[Any, Any, Any]:
        from rigplane.runtime.session_lifecycle import CoreRadioSessionLifecycle

        mech = _GrantGatedLifecycleMechanism(busy_first=busy_first)
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=30.0,
            not_ready_cooldown_s=30.0,
            max_connect_attempts=5,
            first_connect_busy_cooldown_s=30.0,
            first_connect_busy_budget_s=600.0,
            first_connect_busy_live_holder_after_s=None,
        )
        radio = _LifecycleBusyHoldRadio(lifecycle, mech)
        composition = _busy_hold_composition()
        return radio, lifecycle, composition

    @staticmethod
    def _patches(radio: Any, composition: Any) -> Any:
        return (
            patch("rigplane.cli.create_radio", return_value=radio),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli.ManagedTxComposition", return_value=composition),
            patch("rigplane.web.server.WebServer", _BusyHoldWebServer),
        )

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_disconnect_during_busy_hold_keeps_serving(
        self, virtual_clock: VirtualClock
    ) -> None:
        """The cancelled background enter ends serving only at shutdown."""

        import asyncio

        from rigplane.cli import _run

        radio, lifecycle, composition = self._make(busy_first=True)
        _BusyHoldWebServer.instances.clear()
        args = self._args()
        p1, p2, p3, p4 = self._patches(radio, composition)
        with p1, p2, p3, p4:
            run_task = asyncio.ensure_future(_run(args))
            try:
                await await_until(
                    lambda: (
                        bool(_BusyHoldWebServer.instances)
                        and "serve-start" in _BusyHoldWebServer.instances[-1].events
                    ),
                    timeout=5.0,
                )
            except (asyncio.TimeoutError, TimeoutError, AssertionError):
                # MOR-3938: await_until names its expiry with an
                # AssertionError; a stalled startup must still cancel the
                # run task instead of leaking it.
                run_task.cancel()
                pytest.fail("serve did not start while the connect held busy")
            server = _BusyHoldWebServer.instances[-1]
            assert lifecycle.startup_busy_hold_event.is_set()

            # The operator disconnect path (HTTP/WS) calls disconnect()
            # even when not connected: the background enter ends
            # cancelled here.
            await radio.disconnect()
            await await_until(
                lambda: (
                    lifecycle.state is not None
                    and lifecycle.state.name == "DISCONNECTED"
                ),
                timeout=5.0,
            )

            # Still serving after a bounded wait: no Error, no exit, the
            # listener task still held.
            await virtual_clock.elapse(1.0)
            assert not run_task.done()
            assert "serve-cancelled" not in server.events
            assert "serve-returned" not in server.events
            assert radio.exits == []

            # Intentional shutdown ends cleanly: rc 0, radio exit once.
            run_task.cancel()
            result = await run_task

        assert result == 0
        assert len(radio.exits) == 1
        composition.transport_ready.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_disconnect_after_normal_start_keeps_serving(
        self, virtual_clock: VirtualClock
    ) -> None:
        """Control: the same disconnect after a normal start keeps serving."""

        import asyncio

        from rigplane.cli import _run

        radio, lifecycle, composition = self._make(busy_first=False)
        radio._grant.set()
        _BusyHoldWebServer.instances.clear()
        args = self._args()
        p1, p2, p3, p4 = self._patches(radio, composition)
        with p1, p2, p3, p4:
            run_task = asyncio.ensure_future(_run(args))
            try:
                await await_until(
                    lambda: (
                        bool(_BusyHoldWebServer.instances)
                        and "serve-start" in _BusyHoldWebServer.instances[-1].events
                    ),
                    timeout=5.0,
                )
            except (asyncio.TimeoutError, TimeoutError, AssertionError):
                # MOR-3938: await_until names its expiry with an
                # AssertionError; a stalled startup must still cancel the
                # run task instead of leaking it.
                run_task.cancel()
                pytest.fail("serve did not start after the normal connect")
            server = _BusyHoldWebServer.instances[-1]
            assert lifecycle.startup_busy_hold_event.is_set() is False

            await radio.disconnect()

            await virtual_clock.elapse(1.0)
            assert not run_task.done()
            assert "serve-cancelled" not in server.events
            assert "serve-returned" not in server.events

            run_task.cancel()
            result = await run_task

        assert result == 0
        assert len(radio.exits) == 1
        composition.transport_ready.assert_awaited_once_with(radio)


class TestFirstSignalShutdownBound:
    """MOR-2875: the bound on a web/station shutdown after its first signal."""

    @staticmethod
    def _record_exits(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
        from rigplane import cli

        monkeypatch.setattr(cli.os, "_exit", lambda code: events.append(f"exit {code}"))

    @staticmethod
    def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]

    @staticmethod
    def _composition(after: ManagedTxState, shutdown: Any) -> MagicMock:
        """Keyed by session web-1 until ``shutdown`` starts, then *after*."""
        keyed = ManagedTxState(
            intent=ManagedTxIntent.ptt("web-1"),
            release_plan=ReleasePlan.PTT_RELEASE,
            tx_started_at_monotonic=1.0,
        )
        started: list[bool] = []

        async def run(termination: Any) -> Any:
            started.append(True)
            return await shutdown(termination)

        composition = MagicMock()
        composition.shutdown = AsyncMock(side_effect=run)
        composition.retry_release_link_now = AsyncMock()
        composition.authority.snapshot_nowait.side_effect = lambda: ManagedTxProjection(
            after if started else keyed, None, None, 4
        )
        return composition

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_a_release_slower_than_the_bound_unkeys_before_the_bound_acts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        virtual_clock: VirtualClock,
    ) -> None:
        import asyncio

        from rigplane.cli import _ManagedTxRadioSession

        events: list[str] = []
        self._record_exits(monkeypatch, events)

        async def slow_unkey(_termination: asyncio.Event) -> None:
            await asyncio.sleep(0.3)  # past the 0.1 s bound, inside its own
            events.append("unkey")

        radio = MagicMock()
        radio.__aexit__ = AsyncMock(side_effect=lambda *_a: events.append("radio exit"))
        composition = MagicMock()
        composition.shutdown = AsyncMock(side_effect=slow_unkey)

        async def shutdown_sequence() -> None:
            await session.__aexit__(None, None, None)

        shutdown = asyncio.create_task(shutdown_sequence())
        backstop = _ShutdownBackstop(shutdown, bound_s=0.1)
        session = _ManagedTxRadioSession(radio, composition, backstop)
        backstop.arm()
        await virtual_clock.elapse(1.0)
        await shutdown
        assert session._shutdown_task is not None
        await session._shutdown_task  # noqa: SLF001
        backstop.disarm()

        assert events == ["unkey", "radio exit"]
        assert self._errors(caplog) == []

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_the_forced_exit_waits_for_a_release_started_after_the_cancel(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        import asyncio

        from rigplane import cli

        events: list[str] = []
        self._record_exits(monkeypatch, events)
        monkeypatch.setattr(cli, "_SHUTDOWN_FORCED_EXIT_GRACE_S", 0.05)
        hang = asyncio.Event()

        async def unkey() -> None:
            await asyncio.sleep(0.3)
            events.append("unkey")

        async def shutdown_sequence() -> None:
            try:
                await hang.wait()  # a step that never finishes
            finally:
                release = asyncio.ensure_future(unkey())
                backstop.protect(release, "unkey", 2.0)
                await asyncio.shield(release)
                await hang.wait()  # and a second one after the release

        shutdown = asyncio.create_task(shutdown_sequence())
        backstop = _ShutdownBackstop(shutdown, bound_s=0.1)
        backstop.arm()
        await virtual_clock.elapse(1.0)
        assert backstop._clock is not None
        await backstop._clock  # noqa: SLF001
        hang.set()
        await asyncio.gather(shutdown, return_exceptions=True)

        assert events == ["unkey", "exit 130"]

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_the_forced_exit_waits_for_a_web_ptt_drain_started_after_the_cancel(
        self, monkeypatch: pytest.MonkeyPatch, virtual_clock: VirtualClock
    ) -> None:
        """The web stop outlasts the bound, then resumes into its PTT drain,
        which reaches the backstop through serve_forever's on_tx_release."""
        import asyncio

        from rigplane import cli
        from rigplane.web import server as web_server
        from rigplane.web.server import WebConfig, WebServer

        events: list[str] = []
        self._record_exits(monkeypatch, events)
        monkeypatch.setattr(cli, "_SHUTDOWN_FORCED_EXIT_GRACE_S", 0.3)
        handlers: list[object] = []
        monkeypatch.setattr(
            web_server,
            "_install_shutdown_signal_handlers",
            lambda _loop, on_signal: handlers.append(on_signal),
        )
        resume, hang = asyncio.Event(), asyncio.Event()

        class _StuckDiscovery:  # a web stop step that outlasts the bound
            async def stop(self) -> None:
                await resume.wait()

        class _Poller:
            def stop(self) -> None:
                pass

            async def drain_tx_safety_commands(self, *, timeout: float) -> None:
                await asyncio.sleep(0.5)
                events.append("unkey")

        srv = WebServer(None, WebConfig(host="127.0.0.1", port=0, discovery=False))

        async def shutdown_sequence() -> None:
            await srv.serve_forever(
                on_shutdown_signal=backstop.arm, on_tx_release=backstop.protect
            )
            resume.set()  # serve_forever returns on the backstop's cancel
            await hang.wait()  # a later step that never finishes

        with patch(
            "rigplane.web.web_startup.asyncio.start_server",
            new=AsyncMock(
                return_value=MagicMock(
                    sockets=[MagicMock(getsockname=lambda: ("127.0.0.1", 0))],
                    wait_closed=AsyncMock(),
                )
            ),
        ):
            shutdown = asyncio.create_task(shutdown_sequence())
            backstop = _ShutdownBackstop(shutdown, bound_s=0.1)
            await await_until(
                lambda: handlers,
                timeout=5.0,
                description="the shutdown signal handler",
            )
            srv._discovery = _StuckDiscovery()
            srv._radio_poller = _Poller()
            handlers[0]()  # the first SIGTERM
            await virtual_clock.elapse(2.0)
            assert backstop._clock is not None
            await backstop._clock  # noqa: SLF001
            assert "unkey" in events
            hang.set()
            await asyncio.gather(shutdown, return_exceptions=True)

        assert events == ["unkey", "exit 130"]

    @pytest.mark.asyncio
    async def test_at_the_bound_pending_tasks_are_logged_and_the_shutdown_cancelled(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import asyncio

        events: list[str] = []
        self._record_exits(monkeypatch, events)

        async def stuck_radio_disconnect() -> None:
            await asyncio.Event().wait()

        async def shutdown_sequence() -> None:
            await stuck_radio_disconnect()

        shutdown = asyncio.create_task(shutdown_sequence(), name="the-shutdown")
        backstop = _ShutdownBackstop(shutdown, bound_s=0.1)
        backstop.arm()
        await asyncio.wait({shutdown}, timeout=2.0)
        backstop.disarm()

        assert shutdown.cancelled()
        assert events == []
        (report,) = self._errors(caplog)
        assert "the-shutdown: " in report
        assert "<locals>.shutdown_sequence -> " in report
        assert "<locals>.stuck_radio_disconnect -> " in report

    @pytest.mark.asyncio
    async def test_the_clock_the_first_signal_starts_stops_when_the_shutdown_ends(
        self,
    ) -> None:
        import asyncio

        from rigplane.cli import _run

        clocks: list[asyncio.Task[None]] = []

        async def first_signal_then_stop(_radio, _args, **kwargs) -> int:
            kwargs["shutdown_backstop"].arm()
            clocks.extend(
                t for t in asyncio.all_tasks() if t.get_name() == "shutdown-backstop"
            )
            return 0

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "web", "--no-rigctld"]
        )
        with (
            patch(
                "rigplane.cli.create_radio",
                return_value=TestProductionManagedTxComposition._Radio(),
            ),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli._cmd_web", side_effect=first_signal_then_stop),
        ):
            assert await _run(args) == 0
        await asyncio.sleep(0)
        stopped = [clock.cancelled() for clock in clocks]
        for clock in clocks:
            clock.cancel()

        assert stopped == [True]

    @pytest.mark.asyncio
    async def test_cmd_web_starts_the_clock_on_the_first_signal(self) -> None:
        from rigplane.cli import _cmd_web

        class FakeWebServer:
            def __init__(self, _radio, _cfg) -> None:
                pass

            async def serve_forever(
                self,
                *,
                on_started=None,
                on_shutdown_signal=None,
                on_tx_release=None,
                before_cancel_all=None,
            ) -> None:
                on_started()
                on_shutdown_signal()
                hooks.extend([on_tx_release, before_cancel_all])

        hooks: list[object] = []
        backstop = MagicMock()
        args = _build_parser().parse_args(["--host", "1.2.3.4", "web", "--no-rigctld"])
        with patch("rigplane.web.server.WebServer", FakeWebServer):
            assert await _cmd_web(AsyncMock(), args, shutdown_backstop=backstop) == 0

        backstop.arm.assert_called_once_with()
        assert hooks == [backstop.protect, backstop.wait_for_releases]

    def test_the_bound_sums_the_step_bounds_and_a_margin(self) -> None:
        from rigplane import cli
        from rigplane.backends._icom_serial_base import _IcomSerialRadioBase
        from rigplane.rigctld import server as rigctld
        from rigplane.web import web_startup

        steps = (
            web_startup.WEB_STOP_TIMEOUT_S,
            rigctld.STOP_TIMEOUT_S,
            cli._MANAGED_TX_SHUTDOWN_S,
            _IcomSerialRadioBase._SERIAL_CIV_WATCHDOG_TEARDOWN_TIMEOUT_S,
        )
        margin = cli._SHUTDOWN_MARGIN_S
        assert margin > 0
        assert cli._first_signal_shutdown_bound_s() == sum(steps) + margin

    def test_the_drain_plus_its_link_try_window_stays_within_four_seconds(self) -> None:
        # A supervisor may kill the process 5 s after SIGTERM (MOR-6714).
        from rigplane import cli

        assert (
            cli._MANAGED_TX_SHUTDOWN_DRAIN_S + cli._MANAGED_TX_SHUTDOWN_LINK_TRY_S
            <= 4.0
        )

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_a_hanging_link_retry_does_not_stretch_the_quit(
        self,
        monkeypatch: pytest.MonkeyPatch,
        virtual_clock: VirtualClock,
    ) -> None:
        import asyncio

        from rigplane import cli

        monkeypatch.setattr(cli, "_MANAGED_TX_SHUTDOWN_DRAIN_S", 0.05)
        monkeypatch.setattr(cli, "_MANAGED_TX_SHUTDOWN_LINK_TRY_S", 0.05)
        monkeypatch.setattr(cli, "_MANAGED_TX_SHUTDOWN_SETTLE_S", 0.05)
        terminated: list[bool] = []
        cancels: list[bool] = []
        hung: list[Any] = []
        release = asyncio.Event()

        async def never_finishes(termination: asyncio.Event) -> None:
            await termination.wait()
            terminated.append(True)
            await release.wait()  # still running after termination

        async def hanging_retry() -> None:
            hung.append(asyncio.current_task())
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancels.append(True)
                await asyncio.Event().wait()  # ignore the first cancel

        pending = ManagedTxEffect(
            ActuationOperation.FORCE_RECEIVE, EffectToken(4, 2, "9")
        )
        composition = self._composition(
            ManagedTxState(
                release_plan=ReleasePlan.FORCE_RELEASE, pending_effect=pending
            ),
            never_finishes,
        )
        composition.retry_release_link_now = AsyncMock(side_effect=hanging_retry)
        work = asyncio.ensure_future(cli._shutdown_managed_tx_composition(composition))
        await virtual_clock.elapse(
            cli._MANAGED_TX_SHUTDOWN_DRAIN_S
            + cli._MANAGED_TX_SHUTDOWN_LINK_TRY_S
            + cli._MANAGED_TX_SHUTDOWN_SETTLE_S
            + 0.05
        )
        assert work.done(), "a hung link retry stretched the quit past its window"
        assert await work is False
        assert terminated == [True]
        assert cancels == [True]
        release.set()
        for task in hung:
            task.cancel()
        await virtual_clock.elapse(0)

    @pytest.mark.asyncio
    @pytest.mark.timeout(30)
    async def test_a_managed_tx_shutdown_that_never_finishes_is_left_after_its_bound(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        virtual_clock: VirtualClock,
    ) -> None:
        import asyncio

        from rigplane import cli

        monkeypatch.setattr(cli, "_MANAGED_TX_SHUTDOWN_DRAIN_S", 0.05)
        monkeypatch.setattr(cli, "_MANAGED_TX_SHUTDOWN_LINK_TRY_S", 0.05)
        monkeypatch.setattr(cli, "_MANAGED_TX_SHUTDOWN_SETTLE_S", 0.05)
        terminated: list[bool] = []
        release = asyncio.Event()

        async def never_finishes(termination: asyncio.Event) -> None:
            await termination.wait()
            terminated.append(True)
            await release.wait()  # still running after termination

        pending = ManagedTxEffect(
            ActuationOperation.FORCE_RECEIVE, EffectToken(4, 2, "9")
        )
        composition = self._composition(
            ManagedTxState(
                release_plan=ReleasePlan.FORCE_RELEASE, pending_effect=pending
            ),
            never_finishes,
        )
        work = asyncio.ensure_future(cli._shutdown_managed_tx_composition(composition))
        await virtual_clock.elapse(1.0)
        await work
        release.set()
        await virtual_clock.elapse(0)

        assert terminated == [True]
        (error,) = self._errors(caplog)
        assert error.startswith(
            "managed TX shutdown: unkey not confirmed, the rig may still be keyed:"
            " session web-1, provider generation 4, attempt 9 force_receive"
            " unanswered; still running"
        )

    @pytest.mark.asyncio
    async def test_a_terminated_managed_tx_shutdown_is_an_unconfirmed_unkey(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from rigplane import cli

        async def terminated(_termination: Any) -> ShutdownResult:
            return ShutdownResult.TERMINATED

        last = ActuationDiagnostic(
            ActuationOperation.FORCE_RECEIVE, ActuationResult.UNCERTAIN, "9"
        )
        composition = self._composition(
            ManagedTxState(
                release_plan=ReleasePlan.FORCE_RELEASE,
                last_actuation=last,
                last_error="attempt deadline expired",
            ),
            terminated,
        )
        await cli._shutdown_managed_tx_composition(composition)

        (error,) = self._errors(caplog)
        assert error.startswith("managed TX shutdown: unkey not confirmed within")
        assert error.endswith(
            "the rig may still be keyed: session web-1, provider generation 4,"
            " attempt 9 force_receive uncertain (attempt deadline expired)"
        )


class TestRemainingPortPreflight:
    def test_no_rigctld_flag_skips_busy_rigctld_port_preflight(self):
        """MOR-1437: --no-rigctld opts out of the rigctld port check entirely —
        a busy rigctld port must not block a clean web-only start.
        """
        import asyncio
        import socket

        from rigplane.cli import _run

        free_web_port = 0

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 0))
            s.listen(1)
            busy_rigctld_port = s.getsockname()[1]

            args = _build_parser().parse_args(
                [
                    "--host",
                    "1.2.3.4",
                    "--model",
                    "IC-7610",
                    "web",
                    "--no-rigctld",
                    "--port",
                    str(free_web_port),
                    "--rigctld-port",
                    str(busy_rigctld_port),
                ]
            )

            mock_radio = MagicMock()
            mock_radio._managed_tx_composition = None
            mock_radio.actuate = AsyncMock()
            mock_radio.set_ptt = AsyncMock()
            mock_radio.install_managed_tx_composition.side_effect = lambda value: (
                setattr(mock_radio, "_managed_tx_composition", value)
            )
            mock_radio.__aenter__ = AsyncMock(return_value=mock_radio)
            mock_radio.__aexit__ = AsyncMock(return_value=False)
            with (
                patch("rigplane.cli.create_radio", return_value=mock_radio),
                patch("rigplane.cli._cmd_web", new_callable=AsyncMock) as cmd_web,
            ):
                cmd_web.return_value = 0
                result = asyncio.run(_run(args))

        assert result == 0
        mock_radio.__aenter__.assert_called_once()
        assert cmd_web.await_args is not None
        assert cmd_web.await_args.args == (mock_radio, args)
        assert (
            cmd_web.await_args.kwargs["managed_tx_composition"]
            is mock_radio._managed_tx_composition
        )

    def test_station_preflight_blocks_on_occupied_rigctld_port_at_managed_host(
        self, capsys
    ):
        """MOR-1437 R1: station always runs managed (web_host forced to
        127.0.0.1, rigctld always on, no --no-rigctld opt-out) — the real
        rigctld listener binds 127.0.0.1 in this mode (see _cmd_web's
        ``rigctld_host``). A wildcard-only preflight probe can
        false-negative against an orphan already bound to 127.0.0.1 (macOS
        SO_REUSEADDR quirk), letting the radio connect anyway — exactly the
        serial multiple-access window this ticket exists to close. The
        preflight must probe the host the real listener will actually use
        (and the other host too, since an orphan could be on either).
        """
        import asyncio
        import socket

        from rigplane.cli import _run

        free_web_port = 0

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            s.listen(1)
            occupied_rigctld_port = s.getsockname()[1]

            args = _build_parser().parse_args(
                [
                    "--host",
                    "1.2.3.4",
                    "--model",
                    "IC-7610",
                    "station",
                    "--port",
                    str(free_web_port),
                    "--rigctld-port",
                    str(occupied_rigctld_port),
                ]
            )
            assert args.web_host == "127.0.0.1"
            assert args.web_rigctld is True

            mock_radio = MagicMock()
            mock_radio.__aenter__ = AsyncMock(return_value=mock_radio)
            mock_radio.__aexit__ = AsyncMock(return_value=False)
            with patch("rigplane.cli.create_radio", return_value=mock_radio):
                result = asyncio.run(_run(args))

        # No serial/LAN session and no pollers — radio never connected.
        mock_radio.__aenter__.assert_not_called()
        mock_radio.__aexit__.assert_not_called()
        assert result == 1
        captured = capsys.readouterr()
        assert str(occupied_rigctld_port) in captured.err
        assert "lsof" in captured.err.lower()


class TestListenFlag:
    """MOR-2954: --listen is the listen address on web/serve/station.

    The subcommand --host stays as a deprecated alias; the global --host
    (the radio's address) is untouched.
    """

    @pytest.mark.parametrize(
        ("command", "dest"),
        [("web", "web_host"), ("serve", "serve_host"), ("station", "web_host")],
    )
    def test_listen_sets_listen_address(self, command, dest):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args([command, "--listen", "127.0.0.1"])
        assert getattr(args, dest) == "127.0.0.1"
        assert mock_stderr.getvalue() == ""

    @pytest.mark.parametrize(
        ("command", "dest"),
        [("web", "web_host"), ("serve", "serve_host"), ("station", "web_host")],
    )
    def test_legacy_host_sets_listen_address_and_warns(self, command, dest):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args([command, "--host", "127.0.0.1"])
        assert getattr(args, dest) == "127.0.0.1"
        err = mock_stderr.getvalue()
        assert "--listen" in err
        assert "deprecat" in err.lower()
        assert len(err.strip().splitlines()) == 1

    @pytest.mark.parametrize(
        ("command", "default"),
        [("web", "0.0.0.0"), ("serve", "0.0.0.0"), ("station", "127.0.0.1")],
    )
    def test_global_host_sets_radio_address_without_warning(self, command, default):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args(["--host", "192.168.1.50", command])
        assert args.host == "192.168.1.50"
        dest = "serve_host" if command == "serve" else "web_host"
        assert getattr(args, dest) == default
        assert mock_stderr.getvalue() == ""

    @pytest.mark.parametrize(
        ("command", "dest"),
        [("web", "web_host"), ("serve", "serve_host"), ("station", "web_host")],
    )
    @pytest.mark.parametrize(
        "argv_tail",
        [
            ["--listen", "127.0.0.1", "--host", "0.0.0.0"],
            ["--host", "0.0.0.0", "--listen", "127.0.0.1"],
        ],
    )
    def test_listen_wins_when_both_given(self, command, dest, argv_tail):
        p = _build_parser()
        with patch("sys.stderr", new_callable=io.StringIO) as mock_stderr:
            args = p.parse_args([command, *argv_tail])
        assert getattr(args, dest) == "127.0.0.1"
        err = mock_stderr.getvalue()
        assert "--listen" in err
        assert "wins" in err

    @pytest.mark.parametrize("command", ["web", "serve", "station"])
    def test_help_shows_listen_and_deprecated_host(self, command, capsys):
        p = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            p.parse_args([command, "--help"])
        assert exc_info.value.code == 0
        out = capsys.readouterr().out
        assert "--listen" in out
        host_line = next(
            line
            for line in out.splitlines()
            if line.strip().startswith("--host ") or line.strip().startswith("--host\t")
        )
        assert "deprecat" in host_line.lower()


class _AlwaysBusyMechanism:
    """A mechanism that busy-rejects every attempt (a live owner holds)."""

    def __init__(self) -> None:
        self.connect_calls = 0
        self.release_calls = 0

    async def connect_attempt(self) -> Any:
        from rigplane.runtime.session_lifecycle import (
            AttemptOutcome,
            AttemptResult,
        )

        self.connect_calls += 1
        return AttemptResult(AttemptOutcome.SESSION_BUSY_REJECT)

    async def release(self) -> None:
        self.release_calls += 1


class _RecordingCapRadio(_LifecycleBusyHoldRadio):
    """A lifecycle radio that records the connect error before re-raising."""

    def __init__(self, lifecycle: Any, mech: Any) -> None:
        super().__init__(lifecycle, mech)
        self.connect_error: BaseException | None = None

    async def __aenter__(self) -> "_RecordingCapRadio":
        try:
            return await super().__aenter__()
        except BaseException as exc:
            self.connect_error = exc
            raise


class TestLiveOwnerExitCode:
    """The live-owner stop exits 3 through the real exit path.

    The rows drive ``_run`` itself (not only a mapping helper) with a
    radio whose first connect runs a real lifecycle into the live-holder
    stop: the awaited start-up path (``status``) and the background
    start-up path (``web`` serving not-ready during the busy hold). An
    ordinary connection error still exits 1.
    """

    @staticmethod
    def _lifecycle_radio() -> Any:
        from rigplane.runtime.session_lifecycle import CoreRadioSessionLifecycle

        mech = _AlwaysBusyMechanism()
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=0.05,
            not_ready_cooldown_s=0.05,
            max_connect_attempts=100,
            first_connect_busy_cooldown_s=0.05,
            first_connect_busy_budget_s=600.0,
            first_connect_busy_live_holder_after_s=0.1,
        )
        return _LifecycleBusyHoldRadio(lifecycle, mech)

    @staticmethod
    def _cap_lifecycle_radio() -> "_RecordingCapRadio":
        from rigplane.runtime.session_lifecycle import CoreRadioSessionLifecycle

        mech = _AlwaysBusyMechanism()
        lifecycle = CoreRadioSessionLifecycle(
            mech,
            reject_cooldown_s=0.2,
            not_ready_cooldown_s=0.2,
            max_connect_attempts=100,
            first_connect_busy_cooldown_s=0.2,
            first_connect_busy_budget_s=1.0,
            first_connect_busy_live_holder_after_s=None,
        )
        return _RecordingCapRadio(lifecycle, mech)

    @staticmethod
    def _patches(radio: Any, composition: Any) -> Any:
        # Like ``TestStartupBusyHoldOrdering._patches`` but without assigning
        # the hold event: the real lifecycle owns it here.
        return (
            patch("rigplane.cli.create_radio", return_value=radio),
            patch("rigplane.cli.check_ports_available"),
            patch("rigplane.cli.ManagedTxComposition", return_value=composition),
            patch("rigplane.web.server.WebServer", _BusyHoldWebServer),
        )

    @pytest.mark.asyncio
    async def test_awaited_live_owner_stop_exits_three(self, capsys: Any) -> None:
        """The awaited first connect maps the live-owner stop to 3."""
        from rigplane.cli import _run

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "status"]
        )
        radio = self._lifecycle_radio()
        with patch("rigplane.cli.create_radio", return_value=radio):
            result = await _run(args)

        assert result == 3
        assert radio.enter_calls == 1
        err = capsys.readouterr().err
        assert "Error: radio busy: another client holds the session" in err
        assert "Check for another active radio client before retrying." in err
        assert "from this computer" not in err

    @pytest.mark.asyncio
    async def test_background_live_owner_stop_exits_three(self, capsys: Any) -> None:
        """The background connect during a busy hold maps the stop to 3."""
        import asyncio

        from rigplane.cli import _run

        radio = self._lifecycle_radio()
        composition = _busy_hold_composition()
        _BusyHoldWebServer.instances.clear()
        args = TestStartupBusyHoldOrdering._args()
        p1, p2, p3, p4 = self._patches(radio, composition)
        with p1, p2, p3, p4:
            run_task = asyncio.ensure_future(_run(args))
            try:
                await await_until(
                    lambda: (
                        bool(_BusyHoldWebServer.instances)
                        and "serve-start" in _BusyHoldWebServer.instances[-1].events
                    ),
                    timeout=10.0,
                )
            except (asyncio.TimeoutError, TimeoutError, AssertionError):
                # MOR-3938: await_until names its expiry with an
                # AssertionError; a stalled startup must still cancel the
                # run task instead of leaking it.
                run_task.cancel()
                pytest.fail("serve did not start while the connect held busy")
            result = await asyncio.wait_for(run_task, timeout=30.0)

        assert result == 3
        err = capsys.readouterr().err
        assert "Error: radio busy: another client holds the session" in err
        assert "Check for another active radio client before retrying." in err
        assert "from this computer" not in err
        composition.transport_ready.assert_not_awaited()
        assert len(radio.exits) == 1

    @pytest.mark.asyncio
    async def test_ordinary_connection_error_exits_one(self, capsys: Any) -> None:
        """An ordinary connection error on the same path still exits 1."""
        from rigplane.cli import _run
        from rigplane.core.exceptions import (
            ConnectionError as RigplaneConnectionError,
        )

        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "status"]
        )

        class _RefusedRadio:
            capabilities: set[str] = set()

            async def __aenter__(self) -> "_RefusedRadio":
                raise RigplaneConnectionError(
                    "Radio session never became ready after 4 resident attempts; "
                    "a foreign client may hold it."
                )

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        with patch("rigplane.cli.create_radio", return_value=_RefusedRadio()):
            result = await _run(args)

        assert result == 1
        err = capsys.readouterr().err
        assert "Error: Radio session never became ready" in err

    @pytest.mark.asyncio
    async def test_busy_budget_cap_exits_one_not_held(
        self, capsys: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The start-up busy-budget cap maps to 1, not to the held subclass.

        Without the live-holder threshold the real lifecycle runs the busy
        loop into its budget cap, which raises the base connection error —
        so ``_run`` reports it as an ordinary runtime error (exit 1), and
        the cap error is not a ``RadioSessionHeldError``.
        """
        from rigplane.cli import _run
        from rigplane.core.exceptions import (
            ConnectionError as RigplaneConnectionError,
        )
        from rigplane.core.exceptions import RadioSessionHeldError
        from rigplane.runtime import session_lifecycle

        clock = VirtualClock()
        clock.scope_to(monkeypatch, session_lifecycle)
        radio = self._cap_lifecycle_radio()
        args = _build_parser().parse_args(
            ["--host", "1.2.3.4", "--model", "IC-7610", "status"]
        )
        with patch("rigplane.cli.create_radio", return_value=radio):
            result = await _run(args)

        assert result == 1
        err = capsys.readouterr().err
        assert "Error: Radio session never became ready: still busy" in err
        assert radio.enter_calls == 1
        assert radio.connect_error is not None
        assert not isinstance(radio.connect_error, RadioSessionHeldError)
        assert isinstance(radio.connect_error, RigplaneConnectionError)
