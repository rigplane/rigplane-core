"""Tests for safe read-only Hamlib probing and candidate ranking."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer, FakeRigctldState
from rigplane.backends.config import RigctldBackendConfig
from rigplane.backends.hamlib_models import HamlibModelCatalog, HamlibModelMetadata
from rigplane.backends.rigctld_client import RigctldTransport
from rigplane.core.hamlib_identity import (
    NO_HAMLIB_MODEL_PLACEHOLDER,
    is_no_hamlib_model_placeholder,
)
from rigplane.discovery import (
    HamlibProbeTarget,
    ProbeOptions,
    probe_hamlib_rigctld_targets,
    rank_hamlib_probe,
)
from rigplane.rigctld.routing import YaesuRouting
from rigplane.testing.timing import (
    VirtualClock,
    await_until_released,
    virtual_clock,
)

_ALLOWED_PROBE_COMMANDS = {r"\get_info", "f", "m", r"\dump_state"}
_FORBIDDEN_PROBE_COMMANDS = {
    "t",
    "T",
    "F",
    "M",
    "V",
    "L",
    "U",
    "S",
    "w",
}


def _catalog(*models: HamlibModelMetadata) -> HamlibModelCatalog:
    return HamlibModelCatalog(models={model.model_id: model for model in models})


def test_disabled_probe_options_do_no_io() -> None:
    def transport_factory(**_kwargs: object) -> object:
        raise AssertionError("disabled probe must not create a transport")

    result = asyncio.run(
        probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host="127.0.0.1", port=4532)],
            options=ProbeOptions(enabled=False),
            _transport_factory=transport_factory,
        )
    )

    assert result == []


async def test_successful_probe_ranks_hint_identity_medium_without_reported_number() -> (
    None
):
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7610", status="Stable")
    )
    state = FakeRigctldState(info="Model 3073 Icom IC-7610")

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port, model_id=3073)],
            options=ProbeOptions(enabled=True, command_timeout=0.1),
            catalog=catalog,
        )

    assert len(results) == 1
    candidate = results[0].candidates[0]
    assert candidate.confidence == "medium"
    assert candidate.suggested_backend == "hamlib"
    assert candidate.suggested_model == "3073 Icom IC-7610"
    assert candidate.safe_next_action == "confirm_model"
    assert {record.operation for record in results[0].audit} == {
        "read_info",
        "read_frequency",
        "read_mode",
        "read_model",
    }
    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS
    assert not (set(server.commands_seen) & _FORBIDDEN_PROBE_COMMANDS)


def test_ranking_returns_multiple_confirmation_candidates_when_ambiguous() -> None:
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7610"),
        HamlibModelMetadata(model_id=3074, name="Icom IC-7600"),
    )

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="private-radio.lan", port=4532),
        catalog=catalog,
        info_text="Icom",
        frequency_readable=True,
        mode_readable=True,
    )

    assert [candidate.suggested_model for candidate in candidates] == [
        "3073 Icom IC-7610",
        "3074 Icom IC-7600",
    ]
    assert {candidate.confidence for candidate in candidates} == {"medium"}
    assert {candidate.safe_next_action for candidate in candidates} == {"confirm_model"}


def test_ranking_full_name_match_is_medium_without_reported_number() -> None:
    """Text alone never confirms: only the reported number does."""
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7300"),
    )

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="radio.local", port=4532),
        catalog=catalog,
        info_text="Icom IC-7300 (rigplane)",
        frequency_readable=True,
        mode_readable=True,
    )

    assert len(candidates) == 1
    assert candidates[0].confidence == "medium"
    assert candidates[0].suggested_model == "3073 Icom IC-7300"
    assert candidates[0].safe_next_action == "confirm_model"


@pytest.mark.parametrize(
    ("model_id", "model_name", "info_text"),
    [
        (3073, "Icom IC-7300", "Icom IC-7300MK2 (rigplane)"),
        (2036, "Kenwood TS-590S", "Kenwood TS-590SG"),
        (1045, "Yaesu FT-450", "Yaesu FT-450D"),
    ],
)
def test_ranking_full_name_match_rejects_longer_model_names(
    model_id: int, model_name: str, info_text: str
) -> None:
    """A longer model name sharing a prefix must not confirm the shorter entry."""
    catalog = _catalog(HamlibModelMetadata(model_id=model_id, name=model_name))

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="radio.local", port=4532),
        catalog=catalog,
        info_text=info_text,
        frequency_readable=True,
        mode_readable=True,
    )

    assert candidates
    assert all(candidate.confidence != "high" for candidate in candidates)


def test_ranking_degrades_to_low_when_catalog_is_unavailable() -> None:
    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="127.0.0.1", port=4532, model_id=9999),
        catalog=HamlibModelCatalog(
            models={},
            degraded_reason="hamlib model list unavailable: tool not found",
        ),
        info_text="Model 9999 Example Rig",
        frequency_readable=True,
        mode_readable=True,
    )

    assert len(candidates) == 1
    assert candidates[0].confidence == "low"
    assert candidates[0].safe_next_action == "manual_configuration_required"


async def test_probe_handles_unsupported_get_info_and_malformed_reads() -> None:
    behavior = FakeRigctldBehavior(
        unsupported_commands={r"\get_info"},
        malformed_responses={"f": b"PRIVATE_FREQUENCY=14074000\n", "m": b"USB\nbad\n"},
    )

    async with FakeRigctldServer(behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.1),
            catalog=_catalog(),
        )

    assert len(results) == 1
    assert results[0].candidates[0].confidence == "low"
    assert {record.status for record in results[0].audit} == {
        "unsupported",
        "malformed",
    }
    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS


async def test_probe_timeout_audit_is_redacted() -> None:
    behavior = FakeRigctldBehavior(command_delays={"f": 0.2})

    async with FakeRigctldServer(behavior=behavior) as server:
        port = server.port
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.01),
            catalog=_catalog(),
        )

    audit_text = repr(results[0].audit)
    assert "timeout" in audit_text
    assert server.host not in audit_text
    assert str(port) not in audit_text
    assert "14074000" not in audit_text
    assert r"\get_info" not in audit_text
    assert "PRIVATE" not in audit_text


async def test_probe_cancellation_closes_transport() -> None:
    behavior = FakeRigctldBehavior(command_delays={"f": 1.0})

    async with FakeRigctldServer(behavior=behavior) as server:
        task = asyncio.create_task(
            probe_hamlib_rigctld_targets(
                [HamlibProbeTarget(host=server.host, port=server.port)],
                options=ProbeOptions(enabled=True, command_timeout=2.0),
                catalog=_catalog(),
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS


async def test_probe_bounds_concurrency_and_serializes_same_target() -> None:
    active_total = 0
    max_total = 0
    active_by_target: dict[tuple[str, int], int] = {}
    max_by_target: dict[tuple[str, int], int] = {}
    commands: list[str] = []

    class TrackingTransport:
        def __init__(self, *, host: str, port: int, timeout: float) -> None:
            self.host = host
            self.port = port
            self.timeout = timeout
            self.closed = False
            self.connected = False

        async def connect(self) -> None:
            nonlocal active_total, max_total
            key = (self.host, self.port)
            active_total += 1
            active_by_target[key] = active_by_target.get(key, 0) + 1
            max_total = max(max_total, active_total)
            max_by_target[key] = max(
                max_by_target.get(key, 0),
                active_by_target[key],
            )
            self.connected = True

        async def query(
            self,
            command: str,
            *,
            response_lines: int,
            require_trailing_newline: bool = False,
        ) -> list[str]:
            commands.append(command)
            await asyncio.sleep(0.01)
            if command == r"\get_info":
                return ["Model 3073 Icom IC-7610"]
            if command == "f":
                return ["14074000"]
            if command == "m":
                return ["USB", "2400"]
            if command == r"\dump_state":
                return ["1", "3073"]
            raise AssertionError(f"unexpected command {command}")

        async def close(self) -> None:
            nonlocal active_total
            if self.closed or not self.connected:
                return
            key = (self.host, self.port)
            self.closed = True
            self.connected = False
            active_total -= 1
            active_by_target[key] -= 1

    catalog = _catalog(HamlibModelMetadata(model_id=3073, name="Icom IC-7610"))

    results = await probe_hamlib_rigctld_targets(
        [
            HamlibProbeTarget(host="target-a.example", port=4532, model_id=3073),
            HamlibProbeTarget(host="target-a.example", port=4532, model_id=3073),
            HamlibProbeTarget(host="target-b.example", port=4532, model_id=3073),
        ],
        options=ProbeOptions(enabled=True, max_concurrency=2, command_timeout=0.2),
        catalog=catalog,
        _transport_factory=TrackingTransport,
    )

    assert len(results) == 3
    assert max_total <= 2
    assert max_by_target[("target-a.example", 4532)] == 1
    assert set(commands) <= _ALLOWED_PROBE_COMMANDS


async def test_probe_identifies_dummy_from_dump_state_model_number() -> None:
    """``rigctld -m 1`` shape: ``\\get_info`` names nothing, line 2 is ``1``."""
    catalog = _catalog(
        HamlibModelMetadata(model_id=1, name="Hamlib Dummy"),
        HamlibModelMetadata(model_id=6, name="Hamlib Dummy No VFO"),
    )
    state = FakeRigctldState(info="Nothing much (dummy)", dump_state_model_id=1)

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == "1 Hamlib Dummy"
    assert candidate.confidence == "high"
    assert candidate.safe_next_action == "read_only_probe_confirmed"
    assert results[0].reported_model_id == 1
    # The reported number adds no ``observedIdentity`` key.
    assert set(candidate.observed_identity) == {
        "rigctld_endpoint",
        "rigctld_info",
        "frequency",
        "mode",
    }
    assert {record.operation for record in results[0].audit} == {
        "read_info",
        "read_frequency",
        "read_mode",
        "read_model",
    }
    assert {record.status for record in results[0].audit} == {"ok"}
    # The multi-line reply goes last, so its unread tail dies with the
    # connection instead of shifting a later command.
    assert server.commands_seen == [r"\get_info", "f", "m", r"\dump_state"]
    assert set(server.commands_seen) <= _ALLOWED_PROBE_COMMANDS
    assert not (set(server.commands_seen) & _FORBIDDEN_PROBE_COMMANDS)


@pytest.mark.parametrize(
    ("model_id", "name", "info"),
    [
        (2037, "Kenwood TS-590SG", "Generic serial CAT device"),
        (1036, "Yaesu FT-891", "USB serial port"),
    ],
)
async def test_probe_identifies_radio_from_dump_state_when_info_names_nothing(
    model_id: int, name: str, info: str
) -> None:
    catalog = _catalog(HamlibModelMetadata(model_id=model_id, name=name))
    state = FakeRigctldState(info=info, dump_state_model_id=model_id)

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == f"{model_id} {name}"
    assert candidate.confidence == "high"
    assert candidate.safe_next_action == "read_only_probe_confirmed"
    assert server.commands_seen[-1] == r"\dump_state"


async def test_probe_refused_dump_state_behaves_as_before() -> None:
    """An endpoint refusing ``\\dump_state`` ranks exactly as it used to."""
    catalog = _catalog(
        HamlibModelMetadata(model_id=1, name="Hamlib Dummy"),
        HamlibModelMetadata(model_id=6, name="Hamlib Dummy No VFO"),
    )
    state = FakeRigctldState(info="Nothing much (dummy)")

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    # The free text only shares the "dummy" token, so both models stay
    # medium-confidence confirmation candidates, as before the change.
    assert [candidate.suggested_model for candidate in results[0].candidates] == [
        "1 Hamlib Dummy",
        "6 Hamlib Dummy No VFO",
    ]
    assert {candidate.confidence for candidate in results[0].candidates} == {"medium"}
    assert {record.status for record in results[0].audit} >= {"unsupported"}
    assert {
        record.operation
        for record in results[0].audit
        if record.status == "unsupported"
    } == {"read_model"}
    assert results[0].reported_model_id is None


async def test_probe_malformed_dump_state_model_number_is_ignored() -> None:
    catalog = _catalog(HamlibModelMetadata(model_id=3078, name="Icom IC-7610"))
    behavior = FakeRigctldBehavior(
        malformed_responses={r"\dump_state": b"1\nnot-a-number\n"}
    )
    state = FakeRigctldState(info="Model 3078 Icom IC-7610")

    async with FakeRigctldServer(state=state, behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == "3078 Icom IC-7610"
    assert candidate.confidence == "medium"
    assert candidate.safe_next_action == "confirm_model"
    assert {(record.operation, record.status) for record in results[0].audit} >= {
        ("read_model", "malformed")
    }


async def test_probe_malformed_dump_state_protocol_version_is_ignored() -> None:
    """Line 1 must be an integer too: a non-integer first line is no header."""
    catalog = _catalog(HamlibModelMetadata(model_id=3078, name="Icom IC-7610"))
    behavior = FakeRigctldBehavior(malformed_responses={r"\dump_state": b"one\n3078\n"})
    state = FakeRigctldState(info="Model 3078 Icom IC-7610")

    async with FakeRigctldServer(state=state, behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == "3078 Icom IC-7610"
    assert candidate.confidence == "medium"
    assert candidate.safe_next_action == "confirm_model"
    assert {(record.operation, record.status) for record in results[0].audit} >= {
        ("read_model", "malformed")
    }


@pytest.mark.parametrize("fragment", [b"1\n20", b"1\n2037"])
async def test_probe_ignores_dump_state_number_cut_off_by_eof(fragment: bytes) -> None:
    """A number line that never got its newline is not a reported number."""
    catalog = _catalog(HamlibModelMetadata(model_id=2037, name="Kenwood TS-590SG"))
    behavior = FakeRigctldBehavior(partial_replies={r"\dump_state": fragment})
    state = FakeRigctldState(info="None")

    async with FakeRigctldServer(state=state, behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model is None
    assert candidate.confidence != "high"
    assert not any(
        record.operation == "read_model" and record.status == "ok"
        for record in results[0].audit
    )


async def test_probe_reads_dump_state_header_without_waiting_for_the_tail() -> None:
    """Two complete header lines are enough; the rest of the reply never comes."""
    catalog = _catalog(HamlibModelMetadata(model_id=2037, name="Kenwood TS-590SG"))
    behavior = FakeRigctldBehavior(malformed_responses={r"\dump_state": b"1\n2037\n"})
    state = FakeRigctldState(info="None")

    async with FakeRigctldServer(state=state, behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == "2037 Kenwood TS-590SG"
    assert candidate.confidence == "high"
    assert candidate.safe_next_action == "read_only_probe_confirmed"
    assert {(record.operation, record.status) for record in results[0].audit} >= {
        ("read_model", "ok")
    }


async def test_probe_unknown_dump_state_number_matches_nothing() -> None:
    catalog = _catalog(HamlibModelMetadata(model_id=3078, name="Icom IC-7610"))
    state = FakeRigctldState(info="Model 3078 Icom IC-7610", dump_state_model_id=9999)

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == "3078 Icom IC-7610"
    assert candidate.confidence == "medium"
    assert candidate.safe_next_action == "confirm_model"
    assert all(item.kind != "rigctld_dump_state" for item in candidate.evidence)
    # Ranking drops a number it cannot name; the result still carries it.
    assert results[0].reported_model_id == 9999


@pytest.mark.parametrize(
    ("mode", "readable"),
    [
        ("USB", True),
        ("C4FM", True),
        ("FM-D", True),
        ("DATA_U", True),
        ("3", False),
        ("1USB", False),
    ],
)
async def test_probe_mode_read_needs_a_mode_name(mode: str, readable: bool) -> None:
    """``m`` must answer with a mode name; a number alone is not one."""
    catalog = _catalog(HamlibModelMetadata(model_id=2037, name="Kenwood TS-590SG"))
    state = FakeRigctldState(mode=mode, info="None", dump_state_model_id=2037)

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=catalog,
        )

    audit = {(record.operation, record.status) for record in results[0].audit}
    assert (("read_mode", "ok") in audit) is readable
    candidate = results[0].candidates[0]
    assert (candidate.confidence == "high") is readable


_RECORDED_RIGCTLD_CASES = [
    (1, "Dummy", "4_6_2"),
    (1, "Dummy", "4_7_2"),
    (2037, "TS-590SG", "4_6_2"),
    (2037, "TS-590SG", "4_7_2"),
    (1036, "FT-891", "4_6_2"),
    (1036, "FT-891", "4_7_2"),
]


def _recorded_catalog() -> HamlibModelCatalog:
    return _catalog(
        HamlibModelMetadata(model_id=1, name="Dummy"),
        HamlibModelMetadata(model_id=2037, name="TS-590SG"),
        HamlibModelMetadata(model_id=1036, name="FT-891"),
    )


def _recorded_rigctld_state(model_id: int, hamlib_version: str) -> FakeRigctldState:
    """Replay a real ``rigctld`` recording for *model_id* and Hamlib version.

    The ``\\get_info`` fixture carries the reply line; the ``\\dump_state``
    fixture is served byte for byte instead of the hand-written block.
    """
    fixture_dir = Path(__file__).parent / "fixtures"
    info = (
        (fixture_dir / f"rigctld_get_info_{model_id}_{hamlib_version}.txt")
        .read_text(encoding="ascii")
        .splitlines()[0]
    )
    dump_raw = (
        fixture_dir / f"rigctld_dump_state_{model_id}_{hamlib_version}.txt"
    ).read_bytes()
    return FakeRigctldState(info=info, dump_state_raw=dump_raw)


@pytest.mark.parametrize(
    ("model_id", "model_name", "hamlib_version"), _RECORDED_RIGCTLD_CASES
)
async def test_probe_replays_recorded_rigctld_replies(
    model_id: int, model_name: str, hamlib_version: str
) -> None:
    """Every recording identifies one ``high`` candidate by reported number."""
    async with FakeRigctldServer(
        state=_recorded_rigctld_state(model_id, hamlib_version)
    ) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=_recorded_catalog(),
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == f"{model_id} {model_name}"
    assert candidate.confidence == "high"
    assert candidate.safe_next_action == "read_only_probe_confirmed"
    assert server.commands_seen[-1] == r"\dump_state"


async def test_probe_refused_get_info_with_number_present_is_high() -> None:
    """A reported number with readable frequency and mode confirms alone."""
    behavior = FakeRigctldBehavior(unsupported_commands={r"\get_info"})
    state = _recorded_rigctld_state(2037, "4_7_2")

    async with FakeRigctldServer(state=state, behavior=behavior) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=_recorded_catalog(),
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model == "2037 TS-590SG"
    assert candidate.confidence == "high"
    assert candidate.safe_next_action == "read_only_probe_confirmed"


async def test_probe_unusable_number_and_anonymous_info_is_unchanged() -> None:
    """No usable number and a ``\\get_info`` naming nothing: as before."""
    state = FakeRigctldState(info="None")

    async with FakeRigctldServer(state=state) as server:
        results = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True, command_timeout=0.5),
            catalog=_recorded_catalog(),
        )

    assert len(results) == 1
    assert len(results[0].candidates) == 1
    candidate = results[0].candidates[0]
    assert candidate.suggested_model is None
    assert candidate.confidence == "medium"
    assert candidate.safe_next_action == "confirm_model"


def test_rank_hint_disagreeing_with_reported_number_keeps_both_manual() -> None:
    """A hint naming another model than the reported number confirms nothing.

    Both stay candidates for the operator, the hinted one first.
    """
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7300"),
        HamlibModelMetadata(model_id=2037, name="Kenwood TS-590SG"),
    )

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="127.0.0.1", port=4532, model_id=3073),
        catalog=catalog,
        frequency_readable=True,
        mode_readable=True,
        dump_state_model_id=2037,
    )

    assert [candidate.suggested_model for candidate in candidates] == [
        "3073 Icom IC-7300",
        "2037 Kenwood TS-590SG",
    ]
    assert {candidate.confidence for candidate in candidates} == {"medium"}
    assert {candidate.safe_next_action for candidate in candidates} == {"confirm_model"}
    for candidate in candidates:
        mismatch = [
            item for item in candidate.evidence if item.kind == "rigctld_dump_state"
        ]
        # A plain status: the raw reported number stays out of the payload.
        assert [(item.status, item.detail) for item in mismatch] == [("mismatch", None)]


def test_rank_hint_with_unlisted_reported_number_is_not_high() -> None:
    """A hint alone never confirms, even with a reported number."""
    catalog = _catalog(HamlibModelMetadata(model_id=3073, name="Icom IC-7300"))

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="127.0.0.1", port=4532, model_id=3073),
        catalog=catalog,
        frequency_readable=True,
        mode_readable=True,
        dump_state_model_id=9999,
    )

    assert len(candidates) == 1
    assert candidates[0].suggested_model == "3073 Icom IC-7300"
    assert candidates[0].confidence == "medium"
    assert candidates[0].safe_next_action == "confirm_model"
    assert any(
        item.kind == "rigctld_dump_state" and item.status == "mismatch"
        for item in candidates[0].evidence
    )


def test_rank_hint_without_reported_number_is_not_high() -> None:
    """A selected model id with no reported number stays ``medium``."""
    catalog = _catalog(
        HamlibModelMetadata(model_id=3073, name="Icom IC-7300"),
    )

    candidates = rank_hamlib_probe(
        target=HamlibProbeTarget(host="127.0.0.1", port=4532, model_id=3073),
        catalog=catalog,
        frequency_readable=True,
        mode_readable=True,
    )

    assert len(candidates) == 1
    assert candidates[0].suggested_model == "3073 Icom IC-7300"
    assert candidates[0].confidence == "medium"
    assert candidates[0].safe_next_action == "confirm_model"


@pytest.mark.timeout(60)  # only stops a hang
@virtual_clock
async def test_target_timeout_keeps_finished_reads(clock: VirtualClock) -> None:
    """An overall target timeout keeps the reads that already finished."""
    from rigplane.backends.discovery import build_hamlib_discovery_payload

    catalog = _catalog(HamlibModelMetadata(model_id=3073, name="Icom IC-7610"))
    # The last reply never comes, so only the target timeout can end the probe.
    behavior = FakeRigctldBehavior(silent_commands={r"\dump_state"})
    state = FakeRigctldState(info="Model 3073 Icom IC-7610", dump_state_model_id=3073)
    # The transport drains stale bytes with a 1 ms wait before each command, so
    # virtual time has to move while the three reads run. The limits are far above
    # anything the steps below can release (at most 30 s), so time cannot decide.
    options = ProbeOptions(enabled=True, command_timeout=2000.0, target_timeout=1000.0)

    async with FakeRigctldServer(state=state, behavior=behavior) as server:
        probe = asyncio.ensure_future(
            probe_hamlib_rigctld_targets(
                [HamlibProbeTarget(host=server.host, port=server.port)],
                options=options,
                catalog=catalog,
            )
        )
        # The probe asks for the model only after the other reads were answered.
        # The bound only stops a hang.
        await await_until_released(
            lambda: any("dump_state" in line for line in server.commands_seen),
            clock,
            step=0.01,
            interval=0.01,
            timeout=30.0,
            description="the probe to ask for the model",
        )
        await clock.elapse(options.target_timeout)
        results = await probe

    assert len(results) == 1
    by_operation = {(record.operation, record.status) for record in results[0].audit}
    assert ("read_info", "ok") in by_operation
    assert ("read_frequency", "ok") in by_operation
    assert ("read_mode", "ok") in by_operation
    assert ("probe_target", "timeout") in by_operation

    payload = build_hamlib_discovery_payload(
        catalog=catalog,
        serial_radios=[],
        serial_scan_enabled=False,
        candidates_requested=False,
        validation_results=results,
    )
    validation = payload["validation"]
    assert validation["frequencyReadable"] is True
    assert validation["modeReadable"] is True
    assert validation["answered"] is True
    assert validation["status"] == "partial"


class _SlowRadioTransport(RigctldTransport):
    """An endpoint whose answers take the given time; no socket is opened."""

    replies = {
        r"\get_info": ["None"],
        "f": ["14074000"],
        "m": ["USB", "2400"],
        r"\dump_state": ["1", "1005"],
    }

    def __init__(self, *, delays: dict[str, float], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._delays = delays

    async def connect(self) -> None:
        await asyncio.sleep(self._delays.get("connect", 0.0))

    async def query(
        self, command: str, *, response_lines: int, **_kwargs: Any
    ) -> list[str]:
        await asyncio.wait_for(
            asyncio.sleep(self._delays.get(command, 0.0)), timeout=self.timeout
        )
        return self.replies[command][:response_lines]


@pytest.mark.parametrize(
    "delays",
    [
        # 344 status bytes, 11 bits each, at 4800 baud (FT-747 class).
        pytest.param({"f": 0.79, "m": 0.79}, id="long-status-at-4800-baud"),
        # One lost answer: Hamlib's longest serial read limit, then the retry.
        pytest.param({"f": 3.1}, id="one-retry-after-3s-read-limit"),
        # Every step slow, each inside its own limit.
        pytest.param(
            {
                "connect": 4.9,
                r"\get_info": 4.9,
                "f": 4.9,
                "m": 4.9,
                r"\dump_state": 4.9,
            },
            id="whole-sequence-fits-the-target-limit",
        ),
    ],
)
@virtual_clock
async def test_default_limits_confirm_a_slow_radio(
    clock: VirtualClock, delays: dict[str, float]
) -> None:
    probe = asyncio.ensure_future(
        probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host="radio.example")],
            options=ProbeOptions(enabled=True),
            catalog=_catalog(HamlibModelMetadata(model_id=1005, name="Yaesu FT-747GX")),
            _transport_factory=partial(_SlowRadioTransport, delays=delays),
        )
    )
    await clock.elapse(60.0)
    (result,) = await probe

    assert {record.status for record in result.audit} == {"ok"}
    assert result.candidates[0].confidence == "high"


def test_probe_waits_as_long_as_the_backend_it_recommends() -> None:
    assert ProbeOptions().command_timeout == RigctldBackendConfig(host="x").timeout


@pytest.mark.parametrize("info", ["Yaesu FT-DX1 (rigplane)", "Icom G7250 (rigplane)"])
async def test_rigplane_placeholder_number_does_not_confirm_dummy(info: str) -> None:
    """RigPlane sends ``1`` for a radio without a Hamlib number, not for Dummy."""
    state = FakeRigctldState(info=info, dump_state_model_id=NO_HAMLIB_MODEL_PLACEHOLDER)

    async with FakeRigctldServer(state=state) as server:
        (result,) = await probe_hamlib_rigctld_targets(
            [HamlibProbeTarget(host=server.host, port=server.port)],
            options=ProbeOptions(enabled=True),
            catalog=_catalog(HamlibModelMetadata(model_id=1, name="Hamlib Dummy")),
        )

    assert result.reported_model_id is None
    assert [c.suggested_model for c in result.candidates] == [None]
    assert result.candidates[0].confidence == "medium"
    assert result.candidates[0].safe_next_action == "confirm_model"


def test_rigplane_server_replies_are_recognised_as_placeholder() -> None:
    """The probe's rule holds for what the server really sends."""
    routing = YaesuRouting(object(), max_power_w=100.0, hamlib_model_id=None)

    assert is_no_hamlib_model_placeholder(
        routing.get_info(), int(routing.dump_state()[1])
    )
    assert not is_no_hamlib_model_placeholder("Nothing much (dummy)", 1)
