"""MOR-1814 — rigctld scales RF power by the radio's rated maximum.

Hamlib's ``RFPOWER`` is a fraction of the rig's rated maximum TX power, and
``\\power2mW`` / ``\\mW2power`` convert that fraction to and from milliwatts
for clients such as WSJT-X. This server used to scale every radio as if it
rated 100 W — one constant behind the handler's power conversions and one
default read from a config field that does not exist — so an IC-705 answered
``\\power2mW 1.0`` with 100000 mW where its rating is 10 W.

The rated maximum now comes from one place,
:func:`rigplane.rigctld.routing.rated_max_power_w`, which reads
``[power].max_watts`` of the radio's resolved profile. These tests pin that
two radios with different ratings answer differently, that on one radio
reading (``l RFPOWER``), writing (``L RFPOWER``) and both conversions share
one scale, and what a profile without a rating answers.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rigplane.capabilities import CAP_METERS
from rigplane.profiles import RadioProfile, resolve_radio_profile
from rigplane.rigctld import protocol
from rigplane.rigctld.contract import RigctldConfig
from rigplane.rigctld.handler import RigctldHandler
from rigplane.rigctld.protocol import parse_line
from rigplane.rigctld.routing import YaesuRouting, rated_max_power_w
from rigplane.rigctld.server import RigctldServer
from rigplane.testing.timing import VirtualClock, await_until

# Two shipped radios whose ratings differ: the IC-705 is the radio that
# reported 100 W, the IC-7610 really is 100 W and must not move.
_RATED = [("IC-705", 10), ("IC-7610", 100)]
# One fifth of a raw_255 radio's range: exact in six decimals, so a
# fraction converted to milliwatts and back needs no tolerance.
_FIFTH_RAW = 51
_FIFTH = f"{_FIFTH_RAW / 255:.6f}"


class _RawPowerRadio:
    """A raw_255 (CI-V) radio double carrying a real shipped profile."""

    native_power_unit = "raw_255"
    connected = radio_ready = control_connected = True

    def __init__(self, model: str) -> None:
        self.profile = resolve_radio_profile(model=model)
        self.capabilities = {CAP_METERS}
        self.raw_power = 0
        self.power_writes: list[int] = []

    async def get_rf_power(self) -> int:
        return self.raw_power

    async def set_rf_power(self, value: int) -> None:
        self.power_writes.append(value)


class _WattsPowerRadio:
    """A watts-native (Yaesu CAT) radio double carrying a real profile."""

    native_power_unit = "watts"

    def __init__(self, profile: RadioProfile) -> None:
        self.profile = profile
        self.capabilities: set[str] = set()
        self.watts = 0
        self.power_writes: list[int] = []

    async def get_rf_power(self) -> int:
        return self.watts

    async def set_power(self, watts: int) -> None:
        self.power_writes.append(watts)

    def rigctld_routing(self, max_power_w: float) -> YaesuRouting:
        return YaesuRouting(
            self, max_power_w, hamlib_model_id=self.profile.hamlib_model_id
        )


# ---------------------------------------------------------------------------
# The shared scale
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("model", "rated_w"), _RATED)
def test_rating_comes_from_the_attached_profile(model: str, rated_w: int) -> None:
    assert rated_max_power_w(_RawPowerRadio(model)) == float(rated_w)


def test_rating_resolves_from_the_model_when_no_profile_is_attached() -> None:
    """The server already resolves a profile-less radio by its model name."""
    assert rated_max_power_w(SimpleNamespace(model="IC-705")) == 10.0


@pytest.mark.parametrize("shape", ["attached", "model", "nothing"])
def test_profile_without_a_rating_keeps_the_previous_answer(shape: str) -> None:
    """X6100 and X6200 ship no ``[power].max_watts``; a test double has neither.

    Such a radio keeps the 100 W this server always answered, rather than an
    error or 0 — see ``rated_max_power_w``. The row it needs is profile data.
    """
    radio: object
    if shape == "attached":
        radio = SimpleNamespace(profile=resolve_radio_profile(model="X6100"))
    elif shape == "model":
        radio = SimpleNamespace(model="X6200")
    else:
        radio = SimpleNamespace(capabilities=set())

    assert rated_max_power_w(radio) == 100.0


# ---------------------------------------------------------------------------
# \power2mW / \mW2power
# ---------------------------------------------------------------------------


async def test_handler_scales_a_profile_less_radio_by_its_model() -> None:
    """A radio that carries only a model name is rated like its profile."""
    handler = RigctldHandler(SimpleNamespace(model="IC-705"), RigctldConfig())

    resp = await handler.execute(parse_line(b"\\power2mW 1.0 14074000 USB"))

    assert resp.values == ["10000"]


@pytest.mark.parametrize(("model", "rated_w"), _RATED)
async def test_power2mw_and_mw2power_follow_the_profile_rating(
    model: str, rated_w: int
) -> None:
    """``\\power2mW 1.0`` is the radio's rated maximum, not always 100 W."""
    handler = RigctldHandler(_RawPowerRadio(model), RigctldConfig())

    full = await handler.execute(parse_line(b"\\power2mW 1.0 14074000 USB"))
    half = await handler.execute(parse_line(b"\\power2mW 0.5 14074000 USB"))
    back = await handler.execute(
        parse_line(f"\\mW2power {rated_w * 500} 14074000 USB".encode())
    )

    assert full.values == [str(rated_w * 1000)]
    assert half.values == [str(rated_w * 500)]
    assert back.values == ["0.500000"]


# ---------------------------------------------------------------------------
# One scale for reading, writing and both conversions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("model", "rated_w"), _RATED)
async def test_raw_power_radio_read_write_and_conversions_agree(
    model: str, rated_w: int
) -> None:
    """``RFPOWER`` is a fraction of the rated maximum on every path.

    Raw 51 of 255 reads as one fifth on either radio; that fraction is one
    fifth of the radio's own rating in milliwatts and converts back to the
    same fraction; writing it reaches the radio as the same raw byte.
    """
    radio = _RawPowerRadio(model)
    radio.raw_power = _FIFTH_RAW
    handler = RigctldHandler(radio, RigctldConfig(cache_ttl=0))

    read = await handler.execute(parse_line(b"l RFPOWER"))
    assert read.values == [_FIFTH]
    mw = await handler.execute(parse_line(f"\\power2mW {_FIFTH} 14074000 USB".encode()))
    assert mw.values == [str(rated_w * 200)]
    back = await handler.execute(
        parse_line(f"\\mW2power {rated_w * 200} 14074000 USB".encode())
    )
    assert back.values == [_FIFTH]
    written = await handler.execute(parse_line(f"L RFPOWER {_FIFTH}".encode()))
    assert written.ok
    assert radio.power_writes == [_FIFTH_RAW]


@pytest.mark.parametrize(
    ("rated_w", "watts", "fraction"),
    [(100, 50, "0.500000"), (25, 10, "0.400000")],
)
async def test_watts_native_radio_scales_by_its_profile_rating(
    rated_w: int, watts: int, fraction: str
) -> None:
    """A Yaesu CAT radio reports watts; the routing divides by the rating.

    Both shipped Yaesu profiles rate 100 W, so the FTX-1 profile is restated
    at 25 W to tell the profile's rating from a constant.
    """
    profile = replace(resolve_radio_profile(model="FTX-1"), max_watts=rated_w)
    radio = _WattsPowerRadio(profile)
    radio.watts = watts
    handler = RigctldHandler(radio, RigctldConfig())

    read = await handler.execute(parse_line(b"l RFPOWER"))
    assert read.values == [fraction]
    mw = await handler.execute(
        parse_line(f"\\power2mW {fraction} 14074000 USB".encode())
    )
    assert mw.values == [str(watts * 1000)]
    assert (await handler.execute(parse_line(f"L RFPOWER {fraction}".encode()))).ok
    assert radio.power_writes == [watts]


# ---------------------------------------------------------------------------
# On the wire
# ---------------------------------------------------------------------------


@pytest.mark.timeout(30)
async def test_ic705_full_power_on_the_wire(virtual_clock: VirtualClock) -> None:
    """The reported symptom: an IC-705 answers ``\\power2mW 1.0`` with 10 W."""
    radio = _RawPowerRadio("IC-705")
    cfg = RigctldConfig(host="127.0.0.1", port=0, command_timeout=1.0)
    server = RigctldServer(
        radio,  # type: ignore[arg-type]
        cfg,
        _protocol=protocol,
        _handler=RigctldHandler(radio, cfg),
    )
    listener = await asyncio.start_server(server._accept_client, "127.0.0.1", 0)
    server._server = listener
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", listener.sockets[0].getsockname()[1]
    )
    try:
        writer.write(b"\\power2mW 1.0 14074000 USB\n\\mW2power 10000 14074000 USB\n")
        await writer.drain()
        replies = [
            await _reply_line(reader, "the power2mW reply"),
            await _reply_line(reader, "the mW2power reply"),
        ]
        assert replies == [b"10000\n", b"1.000000\n"]
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass
        await server.stop()


async def _reply_line(reader: asyncio.StreamReader, description: str) -> bytes:
    line = asyncio.ensure_future(reader.readline())
    await await_until(line.done, timeout=5.0, description=description)
    return line.result()
