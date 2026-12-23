"""Rigctld raw ``w`` capture-gate parity with the typed ``T 0`` unkey.

A rigctld client that is not the current controller can unkey with the
typed ``T 0`` (``RigctldHandler.execute`` skips ``controller.capture()``
for it).  These rows pin that the raw frames that end a transmission —
PTT off (``1C 00 00``) and the voice TX memory stop (``28 00 00``),
bare or 0x29-wrapped — reach the radio's raw send the same way, while
every other raw payload, the raw tuner-off included, still requires the
controller seat.  The read-only gate still refuses the raw unkey and lets
the typed ``T 0`` through (MOR-1814).  In
managed mode the payload refusal still answers the raw PTT off with
``ERJCTED``, while the raw tuner-off is answered with ``EACCESS`` at
the ingress capture gate.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from test_controller_authority import Safety
from test_rigctld_handler import make_mock_radio
from test_rigctld_managed_context import _AuthorityTouchProbe, _DefaultExecutor

import rigplane.rigctld.handler as rigctld_handler_module
from rigplane.core.command_service import CommandService
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.rigctld.contract import HamlibError, RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.testing.timing import VirtualClock
from rigplane.runtime._poller_types import CommandQueue


def _rx_store(now: float) -> StateStore:
    """Fresh-known-RX store so only the controller gate decides these rows.

    The observation stamp comes from the shared virtual clock, never the
    wall: this file's only direct clock read used to be ``time.monotonic()``
    here, and the handler's own ``time.monotonic()`` (the link-loss gate)
    is scoped to the same clock by each test.
    """
    store = StateStore()
    store.apply(
        Observation(
            path=FieldPath.global_("tx_state", "ptt"),
            value=False,
            source=SourceMetadata(source="test", provider="tests"),
            timestamp_monotonic=now,
            max_age=1e9,
        )
    )
    return store


@pytest.fixture
async def held_controller():
    """``ControllerAuthority`` in remote mode, lease held by another client.

    The rigctld client under test binds no ticket, so every
    ``capture()`` on this authority raises ``ControllerError`` — the
    same installation ``test_web_controller`` uses for its rigctld
    safety-off row.
    """
    safety = Safety()
    authority = safety.authority()
    await authority.set_mode("remote")
    grant = authority.acquire("pro")
    authority.attach(grant["controller_key"], "primary", "native")
    try:
        yield authority
    finally:
        await authority.release(grant["controller_key"])


def _unmanaged_handler(authority, now: float, **config_kwargs):
    radio = make_mock_radio()
    radio._controller_authority = authority
    radio._send_civ_raw = AsyncMock(return_value=None)
    store = _rx_store(now)
    handler = RigctldHandler(radio, RigctldConfig(**config_kwargs), state_store=store)
    return handler, radio


def _managed_handler(authority, now: float):
    radio = make_mock_radio()
    radio._controller_authority = authority
    radio._send_civ_raw = AsyncMock(return_value=None)
    store = _rx_store(now)
    handler = RigctldHandler(
        radio,
        RigctldConfig(),
        state_store=store,
        managed_tx_authority=_AuthorityTouchProbe(),
        command_queue=CommandQueue(),
        command_service=CommandService(executor=_DefaultExecutor(), state_store=store),
    )
    return handler, radio


_TRANSMISSION_END_WIRES = (
    (b"w FE FE 98 E0 1C 00 00 FD", b"\xfe\xfe\x98\xe0\x1c\x00\x00\xfd"),
    (
        b"w FE FE 98 E0 29 00 1C 00 00 FD",
        b"\xfe\xfe\x98\xe0\x29\x00\x1c\x00\x00\xfd",
    ),
    (b"w FE FE 98 E0 28 00 00 FD", b"\xfe\xfe\x98\xe0\x28\x00\x00\xfd"),
    (
        b"w FE FE 98 E0 29 00 28 00 00 FD",
        b"\xfe\xfe\x98\xe0\x29\x00\x28\x00\x00\xfd",
    ),
)


@pytest.mark.parametrize(
    ("wire", "frame"),
    _TRANSMISSION_END_WIRES,
    ids=["ptt-off", "cmd29-ptt-off", "voice-stop", "cmd29-voice-stop"],
)
async def test_unmanaged_raw_transmission_end_skips_controller_capture(
    held_controller,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    wire,
    frame,
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    handler, radio = _unmanaged_handler(held_controller, virtual_clock.now)

    response = await handler.execute(parse_line(wire))

    assert response.ok, (
        "a raw frame that ends a transmission must reach the radio "
        "without holding the controller seat, exactly as the typed T 0 does"
    )
    radio._send_civ_raw.assert_awaited_once_with(frame)


@pytest.mark.parametrize(
    "wire",
    (
        b"w FE FE 98 E0 1C 00 01 FD",
        b"w FE FE 98 E0 03 FD",
        b"w FE FE 98 E0 1C 00 00 00 FD",
        b"w FE FE 98 E0 1C 01 00 FD",
        b"w FE ZZ FD",
    ),
    ids=[
        "raw-ptt-on",
        "non-tx-raw",
        "non-exact-dekey",
        "raw-tuner-off",
        "unparseable-hex",
    ],
)
async def test_unmanaged_non_transmission_end_raw_still_requires_the_controller_seat(
    held_controller,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    wire,
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    handler, radio = _unmanaged_handler(held_controller, virtual_clock.now)

    response = await handler.execute(parse_line(wire))

    assert response.error is HamlibError.EACCESS
    radio._send_civ_raw.assert_not_awaited()


async def test_read_only_still_refuses_the_raw_unkey(
    held_controller,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
):
    """The raw unkey is still a raw frame to ``--read-only`` (MOR-1814 left
    only the typed ``T 0`` through); the typed one has its own row below."""
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    handler, radio = _unmanaged_handler(
        held_controller, virtual_clock.now, read_only=True
    )

    response = await handler.execute(parse_line(b"w FE FE 98 E0 1C 00 00 FD"))

    assert response.error is HamlibError.EACCESS
    radio._send_civ_raw.assert_not_awaited()
    radio.set_ptt.assert_not_awaited()


@pytest.mark.parametrize("wire", [b"T 0", b"\\set_ptt 0"])
async def test_read_only_lets_the_typed_unkey_through(
    held_controller,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    wire,
):
    """MOR-1814: ``--read-only`` stops writes, never a release of transmit.

    RED on the old gate: it answered ``EACCESS`` before any attempt on the
    radio, stranding a keyed transmitter behind a mode that exists to stop
    writes. The reply is the write's real result: ``RPRT 0`` here.
    """
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    handler, radio = _unmanaged_handler(
        held_controller, virtual_clock.now, read_only=True
    )

    response = await handler.execute(parse_line(wire))

    assert response.ok
    radio.set_ptt.assert_awaited_once_with(False)
    radio._send_civ_raw.assert_not_awaited()


async def test_managed_non_controller_raw_dekey_is_refused_by_payload(
    held_controller,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    handler, radio = _managed_handler(held_controller, virtual_clock.now)

    response = await handler.execute(parse_line(b"w FE FE 98 E0 1C 00 00 FD"))

    assert response.error is HamlibError.ERJCTED
    radio._send_civ_raw.assert_not_awaited()


async def test_managed_non_controller_raw_tuner_off_is_refused_at_ingress(
    held_controller,
    virtual_clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
):
    virtual_clock.scope_to(monkeypatch, rigctld_handler_module)
    handler, radio = _managed_handler(held_controller, virtual_clock.now)

    response = await handler.execute(parse_line(b"w FE FE 98 E0 1C 01 00 FD"))

    assert response.error is HamlibError.EACCESS
    radio._send_civ_raw.assert_not_awaited()
