"""MOR-5313: the RX-smoke audio_run row FAILs on zero delivered frames.

The v3.6.0rc3 bench probe (``rx_rows.py``, bench-only at the time) marked a
300 s G7250 LAN run PASS although the client received 0 audio frames: the
row's verdict looked at elapsed time, runtime samples, reopen counters and
the close state, but never at the delivered-frame count. The fixed probe
lives at ``scripts/bench/rx_rows.py``; these tests drive its ``row_audio_run``
offline, with the websocket capture and the ``/api/v1/runtime`` reads stubbed
from fixtures (``tests/fixtures/rx-smoke/``) that model the silent run and its
clean repeat, plus offline regressions for the pre-review findings on
``write`` (a rejected command is no match), ``af_diag`` (the final write
must be accepted) and ``main`` (automatic rows join the exit status).

The script is loaded by path (same shape as
``tests/test_check_radio_smoke.py``) because ``scripts/`` is not a package.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from rigplane.audio._bridge_metrics import BridgeMetrics
from rigplane.web.api_contract import RESPONSE_FIELD_CONTRACTS
from rigplane.web.server import WebServer

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bench" / "rx_rows.py"
_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rx-smoke"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rx_rows", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load()


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8"))


def _last_runtime(counters: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Rebuild the post-window runtime read through the real bridge payload.

    The counters' ``last`` values are merged into a real ``BridgeMetrics``
    shape and served through ``WebServer._runtime_bridge_payload``, mounted
    under the ``bridge`` runtime key exactly as the producer mounts it
    (``server.py`` runtime assembly; a required ``/api/v1/runtime`` key).
    All matched counters of this seam live under ``bridge.stats``.
    """
    assert all(path.startswith("bridge.stats.") for path in counters), (
        f"counters outside bridge.stats need their own producer: {sorted(counters)}"
    )
    assert "bridge" in RESPONSE_FIELD_CONTRACTS["/api/v1/runtime"]["required"]
    stats = BridgeMetrics().to_dict()
    for path, entry in counters.items():
        stats[path.split(".")[-1]] = entry["last"]
    return {
        "bridge": WebServer._runtime_bridge_payload(
            SimpleNamespace(
                _audio_bridge=SimpleNamespace(stats=lambda: stats, running=True)
            )
        )
    }


def _run_audio_row(
    tmp_path: Path, document: dict[str, Any], *, seconds: float = 300.0
) -> tuple[str, dict[str, Any]]:
    """Drive the ported ``row_audio_run`` with capture/runtime stubbed offline.

    ``_audio`` returns the fixture's capture result (everything but the
    recomputed ``transitions``/``counters``); the post-window runtime read
    returns the counters' ``last`` values. Returns (verdict, rows.jsonl row).
    """
    args = SimpleNamespace(
        base="http://127.0.0.1:9",
        radio="G7250-lan",
        out=str(tmp_path),
        client_id="fixture",
        audio_run=seconds,
    )
    worker = probe.Probe(args)
    capture = {
        key: copy.deepcopy(value)
        for key, value in document.items()
        if key not in ("transitions", "counters")
    }

    async def fake_audio(secs: float, sample_runtime: bool = False) -> dict[str, Any]:
        assert secs == seconds and sample_runtime is True
        return copy.deepcopy(capture)

    def fake_get(path: str, timeout: float = 8) -> dict[str, Any]:
        assert path == "/api/v1/runtime"
        return _last_runtime(document["counters"])

    worker._audio = fake_audio  # noqa: SLF001 — the seam under test is the verdict, not the socket
    worker.get = fake_get  # noqa: SLF001 — same; one post-window read per row
    verdict = worker.row_audio_run()

    saved = json.loads((tmp_path / "audio-run.json").read_text(encoding="utf-8"))
    assert saved["counters"] == document["counters"], (
        "the row must recompute the fixture counters from first/last runtime reads"
    )
    assert saved["transitions"] == document["transitions"], (
        "the row must recompute the fixture transitions from the samples"
    )
    line = (
        (tmp_path / "rows.jsonl").read_text(encoding="utf-8").strip().splitlines()[-1]
    )
    row = json.loads(line)
    assert row["row"] == "audio_run" and row["verdict"] == verdict
    return verdict, row


def _pre_mor5313_ok(
    *,
    elapsed_s: float,
    n_samples: int,
    n_errors: int,
    reopen_delta: int | None,
    closed: Any,
    seconds: float,
) -> bool:
    """The row_audio_run verdict before MOR-5313: no frames term.

    Snapshot of the bench condition that marked the silent rc3 run PASS;
    kept so the silent fixture stays a true reproduction of that run.
    """
    return (
        elapsed_s >= seconds - 1
        and n_samples >= seconds - 5
        and n_errors == 0
        and reopen_delta in (None, 0)
        and closed is None
    )


def _reopen_delta(counters: dict[str, dict[str, Any]]) -> int | None:
    deltas = [
        entry["delta"]
        for path, entry in counters.items()
        if re.search("reopen", path, re.I)
    ]
    return sum(deltas) if deltas else None


def test_silent_run_is_fail_with_zero_frames(tmp_path: Path) -> None:
    """The rc3 silent run (0 frames in 300 s) is FAIL under the fixed probe."""
    document = _fixture("audio-run-silent.json")
    assert document["frames"] == 0
    verdict, row = _run_audio_row(tmp_path, document)
    assert verdict == "FAIL", (
        "0 delivered frames must FAIL the audio_run row (MOR-5313)"
    )
    assert row["detail"]["frames"] == 0
    assert row["detail"]["runtime_samples"] == 299


def test_silent_fixture_reproduces_mor5313() -> None:
    """The silent fixture passes the pre-fix rule: it is the observed bug shape."""
    document = _fixture("audio-run-silent.json")
    samples = document["samples"]
    assert _pre_mor5313_ok(
        elapsed_s=document["elapsed_s"],
        n_samples=len(samples),
        n_errors=sum(1 for sample in samples if "error" in sample),
        reopen_delta=_reopen_delta(document["counters"]),
        closed=document["closed"],
        seconds=document["seconds"],
    ), "the silent fixture must keep passing the pre-MOR-5313 rule (the rc3 PASS)"


def test_clean_run_passes(tmp_path: Path) -> None:
    """The clean repeat (32515 frames) stays PASS: the fix changes nothing else."""
    document = _fixture("audio-run-clean.json")
    verdict, row = _run_audio_row(tmp_path, document)
    assert verdict == "PASS"
    assert row["detail"]["frames"] == 32515
    assert row["detail"]["audio_reopen_delta"] is None


@pytest.mark.parametrize(
    ("frames", "expected"),
    [(0, "FAIL"), (1, "PASS")],
    ids=["zero-frames-fail", "one-frame-passes"],
)
def test_frames_boundary(tmp_path: Path, frames: int, expected: str) -> None:
    """The MOR-5313 boundary: PASS needs at least one delivered frame."""
    document = _fixture("audio-run-clean.json")
    document["frames"] = frames
    verdict, row = _run_audio_row(tmp_path, document)
    assert verdict == expected
    assert row["detail"]["frames"] == frames


def _tweak_closed(document: dict[str, Any]) -> None:
    document["closed"] = {"type": "CLOSE", "code": 1006}


def _tweak_elapsed(document: dict[str, Any]) -> None:
    document["elapsed_s"] = 100.0


def _tweak_error(document: dict[str, Any]) -> None:
    document["samples"][5]["error"] = "boom"


def _tweak_short(document: dict[str, Any]) -> None:
    document["samples"] = document["samples"][:-10]


@pytest.mark.parametrize(
    ("tweak", "case"),
    [
        (_tweak_closed, "closed-stream"),
        (_tweak_elapsed, "short-elapsed"),
        (_tweak_error, "sample-error"),
        (_tweak_short, "few-samples"),
    ],
    ids=[
        "closed-stream",
        "short-elapsed",
        "sample-error",
        "few-samples",
    ],
)
def test_other_verdict_terms_preserved(tmp_path: Path, tweak: Any, case: str) -> None:
    """Every non-frames term of the verdict still fails the row (the port
    adds the frames term without weakening the rest)."""
    document = _fixture("audio-run-clean.json")
    tweak(document)
    verdict, _ = _run_audio_row(tmp_path, document)
    assert verdict == "FAIL", f"{case}: the preserved term must still fail the row"


def test_non_reopen_counter_delta_still_passes(tmp_path: Path) -> None:
    """A delta on a real non-reopen counter does not trip the reopen term.

    The producer's bridge stats carry ``rx_underruns``/``tx_overruns`` and no
    numeric ``*reopen*`` counter (the reopen check stays future-proof), so the
    reopen term is pinned from the producer-backed side: underruns happened,
    nothing reopened, the clean run stays PASS.
    """
    document = _fixture("audio-run-clean.json")
    document["counters"]["bridge.stats.rx_underruns"] = {
        "first": 0,
        "last": 5,
        "delta": 5,
    }
    verdict, row = _run_audio_row(tmp_path, document)
    assert verdict == "PASS"
    assert row["detail"]["audio_reopen_delta"] is None


@pytest.mark.parametrize(
    ("code", "reply", "expected"),
    [
        (200, {"ok": True, "name": "set_af_level", "result": {}}, True),
        (403, {"ok": False, "error": "read_only"}, False),
        (409, {"ok": False, "error": "radio_nak"}, False),
        (200, {"ok": False, "error": "command_failed"}, False),
        (200, {"raw": "not json"}, False),
    ],
    ids=["accepted", "forbidden", "nak", "ok-false", "no-envelope"],
)
def test_write_needs_an_accepted_command(
    tmp_path: Path, code: int, reply: dict[str, Any], expected: bool
) -> None:
    """A rejected write is no match even when the readback already equals it.

    Pre-review P1: ``match`` used to be readback equality alone, so a command
    the server rejected still reported PASS when the state was already at the
    target value. The success shape is HTTP 200 plus ``ok: true``
    (``WebServer._handle_http_single_command``).
    """
    worker = probe.Probe(
        SimpleNamespace(
            base="http://127.0.0.1:9",
            radio="R",
            out=str(tmp_path),
            client_id="fixture",
        )
    )
    worker.state = lambda: {"main": {"afLevel": 0.0}}  # noqa: SLF001 — stub the readback
    worker.command = lambda name, params: (code, reply)  # noqa: SLF001 — stub the reply
    record = worker.write("set_af_level", 0.0, settle=0.2)
    assert record["match"] is expected
    assert record["http"] == code
    assert record["reply"] == reply


@pytest.mark.parametrize(
    ("code", "reply", "expected", "af_changed"),
    [
        (200, {"ok": True, "name": "set_af_level", "result": {}}, "PASS", False),
        (403, {"ok": False, "error": "read_only"}, "FAIL", True),
    ],
    ids=["accepted", "rejected"],
)
def test_af_diag_needs_an_accepted_final_write(
    tmp_path: Path, code: int, reply: dict[str, Any], expected: str, af_changed: bool
) -> None:
    """af_diag fails when the target readback came from rejected writes.

    Pre-review P1, sibling of the ``write`` fix: the diagnostic used to judge
    by readback alone, so with AF already at the target every rejected write
    still reported PASS (and disarmed restoration). The final step must be an
    accepted write; intermediate quantization is still tolerated step by step.
    """
    worker = probe.Probe(
        SimpleNamespace(
            base="http://127.0.0.1:9",
            radio="R",
            out=str(tmp_path),
            client_id="fixture",
            af_target=0.0,
            af_steps="2,13,26,2",
        )
    )
    worker.state = lambda: {"main": {"afLevel": 0.0}}  # noqa: SLF001 — stub the readback
    worker.command = lambda name, params: (code, reply)  # noqa: SLF001 — stub the reply
    assert worker.row_af_diag() == expected
    assert worker.af_changed is af_changed


class _MainProbe:
    """Minimal Probe double driving ``main()`` offline (exit-status tests)."""

    af_changed = False
    af_restore = "PASS"
    end_ptt = False

    def __init__(self, args: SimpleNamespace) -> None:
        self.results: dict[str, str] = {}
        self.rows_path = str(Path(args.out) / "rows.jsonl")
        self.ptt_true = 0

    def wait_http(self, timeout: float) -> None:
        pass

    def row_connect(self) -> str:
        return self.row("connect", "PASS", {})

    def row(self, name: str, verdict: str, detail: dict[str, Any], **extra: Any) -> str:
        self.results[name] = verdict
        return verdict

    def save(self, name: str, document: Any) -> None:
        pass

    def restore_dial(self) -> None:
        return None

    def row_af_restore(self) -> str:
        return self.row("af_restore", type(self).af_restore, {})

    def state(self) -> dict[str, Any]:
        return {}

    def facts(self, state: dict[str, Any]) -> dict[str, Any]:
        return {"ptt": type(self).end_ptt}


@pytest.mark.parametrize(
    ("af_changed", "af_restore", "end_ptt", "expected"),
    [
        (False, "PASS", False, 0),
        (True, "PASS", False, 0),
        (True, "FAIL", False, 4),
        (False, "PASS", True, 4),
    ],
    ids=["clean", "restored", "af-restore-fails", "end-state-fails"],
)
def test_exit_status_includes_automatic_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    af_changed: bool,
    af_restore: str,
    end_ptt: bool,
    expected: int,
) -> None:
    """Automatic rows join the exit status (pre-review P1).

    Requested rows PASS in every case; a failed ``af_restore`` or ``end_state``
    must still return nonzero. ``_MainProbe`` needs no server: ``main()``
    only exercises the double.
    """
    _MainProbe.af_changed = af_changed
    _MainProbe.af_restore = af_restore
    _MainProbe.end_ptt = end_ptt
    monkeypatch.setattr(probe, "Probe", _MainProbe)
    rc = probe.main(
        [
            "--base",
            "http://127.0.0.1:9",
            "--radio",
            "R",
            "--out",
            str(tmp_path),
            "--rows",
            "connect",
            "--expect-version",
            "9.9.9",
        ]
    )
    assert rc == expected


def test_probe_is_self_contained() -> None:
    """The probe stays stdlib-only at import and never imports rigplane.

    The bench contract (docstring): self-contained ``stdlib + aiohttp`` that
    never imports the package under test; aiohttp stays function-local so
    offline verdict checks need no third-party install.
    """
    import ast

    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    top_level: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            top_level.add(node.module.split(".")[0])
    assert top_level <= set(sys.stdlib_module_names), (
        f"non-stdlib top-level imports: {sorted(top_level - set(sys.stdlib_module_names))}"
    )
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    assert "rigplane" not in names, "the probe must never import the package under test"
    assert "aiohttp" not in top_level, "aiohttp must stay function-local"
