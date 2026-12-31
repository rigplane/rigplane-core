"""Station hint: channel match, end of the entry, amateur segments (MOR-6492)."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from rigplane.web import eibi
from rigplane.web.band_plan import DEFAULT_BAND_PLANS_DIR, BandPlanRegistry
from rigplane.web.eibi import EiBiProvider

# 2026-12-24 is a Thursday.
_NOON = datetime(2026, 12, 24, 12, 0, 30, tzinfo=timezone.utc)

# EiBi CSV rows (sked-b26 format).
_CATALOGUE = b"""\
7265;0000-2400;;HOL;Radio Europa;NL;Eu;a;0;;
9420;1100-1300;;GRC;Voice of Greece;G;Eu;a;1;;
9890;1100-1300;;THA;Radio Thailand;T;SEA;u;1;;
"""


def _set_utc(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    fixed = Mock(wraps=datetime)
    fixed.now.return_value = now
    monkeypatch.setattr(eibi, "datetime", fixed)


async def _provider(tmp_path: Path, raw: bytes) -> EiBiProvider:
    (tmp_path / "eibi.csv").write_bytes(raw)
    provider = EiBiProvider(cache_dir=tmp_path)
    assert (await provider.load_cache())["status"] == "ok"
    return provider


def _names(provider: EiBiProvider, freq_hz: int) -> list[str]:
    return [entry["station"] for entry in provider.identify(freq_hz)]


@pytest.mark.parametrize("offset_hz", [-5_000, -4_000, -2_001, 2_001, 4_000, 5_000])
async def test_a_neighbouring_channel_is_not_identified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset_hz: int
) -> None:
    _set_utc(monkeypatch, _NOON)
    provider = await _provider(tmp_path, _CATALOGUE)
    assert _names(provider, 7_265_000 + offset_hz) == []


@pytest.mark.parametrize("offset_hz", [-2_000, 0, 2_000])
@pytest.mark.parametrize(
    ("channel_hz", "station"),
    [(9_420_000, "Voice of Greece"), (9_890_000, "Radio Thailand")],
)
async def test_a_31m_channel_names_its_station(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    channel_hz: int,
    station: str,
    offset_hz: int,
) -> None:
    _set_utc(monkeypatch, _NOON)
    provider = await _provider(tmp_path, _CATALOGUE)
    assert _names(provider, channel_hz + offset_hz) == [station]


@pytest.mark.parametrize(
    ("row", "now", "seconds"),
    [
        # Ends today.
        ("9420;1100-1300;;GRC;X;G;Eu;a;1;;", _NOON, 59 * 60 + 30),
        # A 24 h entry is checked again at the UTC day change.
        ("9420;0000-2400;;GRC;X;G;Eu;a;1;;", _NOON, 12 * 3600 - 30),
        # Over midnight, before and after it.
        (
            "9420;2200-0400;;GRC;X;G;Eu;a;1;;",
            datetime(2026, 12, 24, 23, 0, tzinfo=timezone.utc),
            5 * 3600,
        ),
        (
            "9420;2200-0400;;GRC;X;G;Eu;a;1;;",
            datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc),
            3600,
        ),
        # Over midnight with days: is_on_air() checks the new day at 00:00.
        (
            "9420;2200-0400;Th;GRC;X;G;Eu;a;1;;",
            datetime(2026, 12, 24, 23, 0, tzinfo=timezone.utc),
            3600,
        ),
    ],
)
async def test_identify_says_how_long_the_entry_stays_on_the_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: str,
    now: datetime,
    seconds: int,
) -> None:
    _set_utc(monkeypatch, now)
    provider = await _provider(tmp_path, f"{row}\n".encode())
    (entry,) = provider.identify(9_420_000)
    assert entry["on_air_for_s"] == seconds


@pytest.mark.parametrize(
    ("region", "freq_hz", "amateur"),
    [
        ("US", 7_270_000, True),
        ("US", 7_299_999, True),
        ("US", 7_300_000, False),
        ("IARU-R1", 7_270_000, False),
        ("IARU-R1", 7_100_000, True),
        ("IARU-R3", 7_270_000, False),
        # A broadcast segment is not an amateur one.
        ("US", 9_420_000, False),
    ],
)
def test_amateur_segments_follow_the_band_plan_region(
    tmp_path: Path, region: str, freq_hz: int, amateur: bool
) -> None:
    for plan in DEFAULT_BAND_PLANS_DIR.glob("[!_]*.toml"):
        shutil.copy(plan, tmp_path)
    (tmp_path / "_config.toml").write_text(f'[settings]\nregion = "{region}"\n')
    registry = BandPlanRegistry(tmp_path)
    registry.load()
    assert registry.in_amateur_segment(freq_hz) is amateur


@pytest.mark.parametrize(
    ("region", "order"),
    [
        ("US", ["To N America", "To Europe", "To China"]),
        ("IARU-R1", ["To Europe", "To China", "To N America"]),
        ("IARU-R3", ["To China", "To Europe", "To N America"]),
        # An unknown region ranks nothing.
        ("IARU-R9", ["To Europe", "To China", "To N America"]),
    ],
)
async def test_stations_of_one_channel_rank_by_target_area(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, region: str, order: list[str]
) -> None:
    _set_utc(monkeypatch, _NOON)
    rows = b"""\
9420;0000-2400;;GRC;To Europe;G;WEu;a;1;;
9420;0000-2400;;CHN;To China;M;CHN;a;1;;
9420;0000-2400;;CUB;To N America;E;ENA;a;1;;
9421;0000-2400;;XXX;Next channel;E;Glo;a;1;;
"""
    provider = await _provider(tmp_path, rows)
    entries = provider.identify(9_420_000, region=region)
    assert [entry["station"] for entry in entries] == [*order, "Next channel"]


async def test_identify_expiry_is_a_finite_int(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every entry carries a numeric ``on_air_for_s`` (MOR-6492).

    The card re-arms its lookup with ``Date.now() + on_air_for_s * 1000``: a
    non-numeric expiry would read ``NaN`` and fire the next lookup at once.
    """
    _set_utc(monkeypatch, _NOON)
    provider = await _provider(tmp_path, _CATALOGUE)
    entries = provider.identify(9_420_000)
    assert entries
    for entry in entries:
        assert isinstance(entry["on_air_for_s"], int)


def _fcc_line() -> str:
    parts = [""] * 27
    parts[1] = "WBBM"
    parts[2] = "780 kHz"
    parts[10] = "Chicago"
    parts[11] = "IL"
    parts[14] = "50 kW"
    parts[26] = "Audacy"
    return "|".join(parts)


def test_fcc_entry_carries_every_field_the_card_reads() -> None:
    """The FCC fallback entry satisfies the card contract without a schedule."""
    from rigplane.web.eibi import _parse_fcc_pipe

    (entry,) = _parse_fcc_pipe(_fcc_line())
    assert entry["station"] == "WBBM"
    assert entry["freq_khz"] == 780.0
    for field in (
        "language_name",
        "country",
        "target",
        "remarks",
        "band",
        "days",
        "time_str",
    ):
        assert isinstance(entry[field], str), field
    assert entry["on_air"] is True
    assert entry["city"] == "Chicago"
    assert entry["state"] == "IL"
    assert entry["source"] == "FCC"
    assert "on_air_for_s" not in entry


async def test_equal_distance_keeps_channel_order_before_regional_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tuned to 9,420 kHz, 9,419 and 9,421 kHz are equally far (MOR-6492).

    The regional priority ranks entries of one channel only: the nearer
    channel in catalogue order comes first even when the farther channel
    aims at the region and the nearer one does not.
    """
    _set_utc(monkeypatch, _NOON)
    rows = b"""\
9419;0000-2400;;CHN;Far side;M;CHN;a;1;;
9421;0000-2400;;CUB;Near side;E;ENA;a;1;;
"""
    provider = await _provider(tmp_path, rows)
    entries = provider.identify(9_420_000, region="US")
    assert [entry["station"] for entry in entries] == ["Far side", "Near side"]
