"""Deterministic duration-balanced sharding for quick CI (MOR-5314).

Quick loads this plugin with ``-p pytest_shard`` and selects a 1-based leg
with ``--shard I/N``. After pytest's own ``-m``/``-k`` deselection, put each
node ID in order of descending duration and ascending ID on the lightest
shard, breaking load ties by shard index. Each leg and its xdist workers
compute the same partition from the same selected IDs and weights. The
union of the legs is the unsharded selection. Node IDs without a recorded
duration use 0.01 seconds. With missing or invalid timing data, the plugin
warns and uses the original crc32 partition.

To refresh ``tests/fixtures/pytest_durations.json``, extract the
``shard-pytest-output-1`` through ``shard-pytest-output-6`` artifacts from a
single green quick run. These Python 3.11 artifacts cover the full partition.
From the repo root run
``uv run --no-sync python .github/scripts/update_pytest_durations.py
<artifact-dir>/shard-pytest-output-[1-6]/pytest-junit-*.xml``.
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import warnings
import zlib
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest

_DEFAULT_DURATION = Decimal("0.01")


def parse_shard_spec(spec: str) -> tuple[int, int]:
    """Parse ``I/N`` into ``(I, N)`` with ``1 <= I <= N``.

    Raises :class:`pytest.UsageError` for anything else, so a misconfigured
    matrix leg fails its own run instead of silently running a wrong slice.
    """
    index_text, separator, total_text = spec.partition("/")
    if not separator:
        raise pytest.UsageError(
            f"--shard must be I/N with 1 <= I <= N, got {spec!r}"
        ) from None
    try:
        index, total = int(index_text), int(total_text)
    except ValueError as exc:
        raise pytest.UsageError(
            f"--shard must be I/N with 1 <= I <= N, got {spec!r}"
        ) from exc
    if total < 1 or not 1 <= index <= total:
        raise pytest.UsageError(
            f"--shard must be I/N with 1 <= I <= N, got {spec!r}"
        ) from None
    return index, total


def load_durations(path: Path) -> dict[str, Decimal] | None:
    """Load positive weights, or warn and return ``None`` for crc32 fallback."""
    try:
        durations = json.loads(
            path.read_text(encoding="utf-8"), parse_float=Decimal, parse_int=Decimal
        )
        if not isinstance(durations, dict) or not all(
            nodeid and isinstance(seconds, Decimal) and 0 < float(seconds) < math.inf
            for nodeid, seconds in durations.items()
        ):
            raise ValueError(
                "expected a JSON object mapping node IDs to positive seconds"
            )
    except (OSError, ValueError, InvalidOperation, RecursionError) as exc:
        message = (
            f"Could not load pytest durations from {path}: {exc}; falling back to crc32"
        )
        try:
            warnings.warn(message, pytest.PytestWarning, stacklevel=2)
        except pytest.PytestWarning:
            # The fallback also applies when pytest runs with -W error.
            logging.getLogger(__name__).warning(message)
        return None
    return durations


def assign_shards(
    nodeids: Iterable[str], total: int, durations: Mapping[str, Decimal] | None
) -> dict[str, int]:
    """Assign every node ID to one of ``total`` shards, numbered from 1."""
    if durations is None:
        return {
            nodeid: zlib.crc32(nodeid.encode("utf-8")) % total + 1 for nodeid in nodeids
        }

    weighted = [
        (nodeid, durations.get(nodeid, _DEFAULT_DURATION)) for nodeid in nodeids
    ]
    # Equal initial loads and ascending indices already form a min-heap.
    loads = [(Decimal(0), index) for index in range(1, total + 1)]
    assignment = {}
    for nodeid, duration in sorted(weighted, key=lambda item: (-item[1], item[0])):
        load, index = heapq.heappop(loads)
        assignment[nodeid] = index
        heapq.heappush(loads, (load + duration, index))
    return assignment


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("shard")
    group.addoption(
        "--shard",
        action="store",
        default=None,
        metavar="I/N",
        help="Run only the tests of duration-balanced shard I of N (1-based).",
    )
    group.addoption(
        "--shard-durations",
        type=Path,
        metavar="PATH",
        help="Override the repository's pytest duration baseline for --shard.",
    )


def pytest_configure(config: pytest.Config) -> None:
    spec = config.getoption("shard", default=None)
    if spec is None:
        return
    index, total = parse_shard_spec(spec)
    durations_path = config.getoption("shard_durations")
    if durations_path is None:
        durations_path = (
            Path(__file__).resolve().parents[2] / "tests/fixtures/pytest_durations.json"
        )
    config.pluginmanager.register(_ShardSelection(index, total, durations_path))


class _ShardSelection:
    def __init__(self, index: int, total: int, durations_path: Path) -> None:
        self.index = index
        self.total = total
        self.durations_path = durations_path

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(
        self, config: pytest.Config, items: list[pytest.Item]
    ) -> None:
        durations = load_durations(self.durations_path)
        assignment = assign_shards(
            (item.nodeid for item in items), self.total, durations
        )
        kept: list[pytest.Item] = []
        dropped: list[pytest.Item] = []
        for item in items:
            (kept if assignment[item.nodeid] == self.index else dropped).append(item)
        items[:] = kept
        if dropped:
            config.hook.pytest_deselected(items=dropped)
