"""Shared by the short soak runs that need a forced reconnect in their report."""

from __future__ import annotations

import pytest

from scripts.soak import soak_driver


def reconnect_at_least_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give a short soak run its one forced reconnect even on a stalled host.

    The driver starts a cycle only before the run deadline, so a host that
    stalls for longer than the rest of a few-second run records none. A run
    that ends without one gets it after the driver's loop returns.
    """
    loop = soak_driver.SoakDriver._reconnect_loop

    async def loop_then_cycle(driver: soak_driver.SoakDriver) -> None:
        await loop(driver)
        if not driver._reconnects:
            async with driver._exclusive:
                await driver._reconnect_cycle()

    monkeypatch.setattr(soak_driver.SoakDriver, "_reconnect_loop", loop_then_cycle)
