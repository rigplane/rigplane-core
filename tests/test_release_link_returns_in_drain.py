"""MOR-6465: a link that returns inside the shutdown drain carries the release.

Keyed, the link to the radio is lost, the user quits, and the link comes back
2 s into the 3 s drain, between two of the backend's own reconnect tries. The
radio must not stay keyed.

One row per backend family over its simulator, with the production web server
and its poller running, as they do until the drain ends. A failure that starts
with ``SETUP`` says the scenario was not reached and proves nothing.

FAKE RADIOS ONLY: nothing here can key a real radio.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fake_rigctld import FakeRigctldServer
from rigplane import cli
from rigplane.backends.ic705 import Ic705SerialRadio
from rigplane.backends.ic7300 import Ic7300SerialRadio
from rigplane.backends.icom7610.drivers.serial_civ_link import SerialCivLink
from rigplane.backends.rigctld_client.radio import RigctldClientRadio
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.runtime.managed_tx_composition import (
    ManagedTxComposition,
    install_managed_tx_composition,
)
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.web_startup import (
    attach_managed_tx_composition,
    prepare_managed_tx_observation_generation,
)
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.yaesu import FakeCatRadio
from test_yaesu_audio import FakeAudioDriver

pytestmark = [
    pytest.mark.timeout(150),
    pytest.mark.realtime(
        reason="the backends' own reconnect waits and the drain, on the clocks they read"
    ),
]

_LINK_BACK_S = 2.0  # into the 3 s drain
_WIDEN_LIMIT_S = 30.0


@dataclass
class _Rig:
    radio: Any
    keyed: Callable[[], bool]
    drop: Callable[[], Awaitable[None]]
    restore: Callable[[], Awaitable[None]]
    close: Callable[[], Awaitable[None]]
    #: Stop once two tries are this far apart (the wait only grows), and this
    #: long after the second one, so the next own try misses the link.
    widened_s: float
    stop_after_try_s: float
    #: Loop time and outcome of every try to open the link.
    opens: list[tuple[float, bool]] = field(default_factory=list)

    def record(self, open_link: Callable[..., Awaitable[Any]]) -> Any:
        async def recorded(*args: Any, **kwargs: Any) -> Any:
            started = asyncio.get_running_loop().time()
            try:
                result = await open_link(*args, **kwargs)
            except Exception:
                self.opens.append((started, False))
                raise
            self.opens.append((started, True))
            return result

        return recorded

    def widened(self) -> bool:
        failed = [at for at, ok in self.opens if not ok]
        if self.widened_s == 0:
            return bool(failed)
        return len(failed) > 1 and failed[-1] - failed[-2] >= self.widened_s


async def _rigctld_rig() -> _Rig:
    fake = FakeRigctldServer()
    await fake.start()
    host, port, state = fake.host, fake.port, fake.state
    daemons = [fake]
    radio = RigctldClientRadio(host=host, port=port)

    async def restore() -> None:
        daemons.append(FakeRigctldServer(host=host, port=port, state=state))
        await daemons[-1].start()

    async def close() -> None:
        await daemons[-1].stop()

    # Its own wait is a constant 2 s: tries 1.5 s and 3.5 s after the stop.
    rig = _Rig(radio, lambda: state.ptt == 1, fake.stop, restore, close, 0.0, 0.5)
    radio._transport.connect = rig.record(radio._transport.connect)
    return rig


async def _icom_serial_rig(
    radio_type: type[Ic705SerialRadio] | type[Ic7300SerialRadio], fake: CivSerialFake
) -> _Rig:
    device = "civ-serial-fake"  # synthetic node name; no real path is opened
    link = SerialCivLink(
        device=device,
        open_serial_connection=lambda: open_link(),
    )
    radio = radio_type(
        device=device, civ_link=link, _enumerate_serial_ports_fn=lambda: []
    )

    async def drop() -> None:
        fake.usb_vanish()

    async def restore() -> None:
        fake.usb_reappear()

    async def close() -> None:
        return None

    rig = _Rig(radio, lambda: fake.ptt, drop, restore, close, 3.5, 0.0)
    open_link = rig.record(fake.open_serial_connection)
    return rig


async def _yaesu_rig() -> _Rig:
    old, new = FakeCatRadio(), FakeCatRadio()
    await old.start()
    radio = YaesuCatRadio(
        old.device_url, profile="ftx1", audio_driver=FakeAudioDriver()
    )
    current = [old]

    async def restore() -> None:
        await new.start()
        new._ptt = True  # the same radio stayed keyed across the loss
        current[0] = new
        radio._transport._device = new.device_url

    async def close() -> None:
        await new.stop()
        await old.stop()

    rig = _Rig(radio, lambda: current[0].ptt, old.stop, restore, close, 3.5, 0.0)
    radio._transport.connect = rig.record(radio._transport.connect)
    return rig


@pytest.fixture(params=["rigctld", "ic7300-serial", "ic705-serial", "yaesu-cat"])
async def served(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[_Rig, ManagedTxComposition]]:
    build = {
        "rigctld": _rigctld_rig,
        "ic7300-serial": lambda: _icom_serial_rig(
            Ic7300SerialRadio, CivSerialFake(model="IC-7300")
        ),
        "ic705-serial": lambda: _icom_serial_rig(
            Ic705SerialRadio, CivSerialFake(model="IC-705", model_id=b"\xa4")
        ),
        "yaesu-cat": _yaesu_rig,
    }[request.param]
    rig = await build()
    composition = ManagedTxComposition(rig.radio, config_path=tmp_path / "tx.json")
    install_managed_tx_composition(rig.radio, composition)
    server = WebServer(rig.radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    try:
        await rig.radio.connect()
        prepare_managed_tx_observation_generation(server)
        await composition.bind_state_store(server.command_state_store)
        attach_managed_tx_composition(server, composition)
        await asyncio.wait_for(server.start(), timeout=40)
        yield rig, composition
    finally:
        try:
            await cli._shutdown_managed_tx_composition(composition)
        finally:
            try:
                await server.stop()
            finally:
                try:
                    await rig.radio.disconnect()
                finally:
                    await rig.close()


async def test_link_returning_inside_the_drain_carries_the_owed_release(
    served: tuple[_Rig, ManagedTxComposition],
) -> None:
    rig, composition = served
    loop = asyncio.get_running_loop()
    await await_until(
        lambda: composition.authority.snapshot_nowait().provider_generation is not None,
        timeout=20,
        description="SETUP: a managed-TX provider",
    )
    await composition.authority.transmit_on()
    await await_until(rig.keyed, timeout=10, description="SETUP: the radio keyed")

    await rig.drop()
    lost = loop.time()
    rig.opens.clear()
    # A backend that never waits that long has no gap to miss the link in;
    # the row then goes on and must pass.
    while not rig.widened() and loop.time() - lost < _WIDEN_LIMIT_S:
        await asyncio.sleep(0.02)
    assert rig.opens, "SETUP: the backend never tried to reopen the link"
    await asyncio.sleep(rig.stop_after_try_s)

    stopped = loop.time()
    draining = asyncio.create_task(cli._shutdown_managed_tx_composition(composition))
    await asyncio.sleep(_LINK_BACK_S)
    assert not draining.done(), "SETUP: the drain ended before the link was back"
    assert composition.release_required, "SETUP: no release is owed"
    assert rig.keyed(), "SETUP: the radio is not keyed any more"
    await rig.restore()
    back = loop.time() - stopped
    assert back < 2.5, f"SETUP: stalled host, the link was back only after {back:.2f} s"
    await draining

    tries = [(round(at - stopped, 2), ok) for at, ok in rig.opens]
    assert not rig.keyed(), (
        f"RADIO LEFT KEYED: link lost {stopped - lost:.1f} s before the stop, back "
        f"{back:.2f} s after it, drain over at {loop.time() - stopped:.2f} s; "
        f"tries to open the link, seconds from the stop: {tries}"
    )
