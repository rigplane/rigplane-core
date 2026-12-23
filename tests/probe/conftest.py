"""Fixtures shared by the probe tests."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from rigplane.cli import _probe as probe_cli


@pytest.fixture
def probe_day(monkeypatch: pytest.MonkeyPatch) -> str:
    """Fix the day the probe puts into its default file name; return it.

    A test that reads the date itself disagrees with the product when UTC
    midnight passes between the two reads.
    """

    class _Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 2, 12, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(probe_cli, "datetime", _Fixed)
    return "2026-01-02"
