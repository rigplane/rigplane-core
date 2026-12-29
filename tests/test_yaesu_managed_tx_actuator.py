"""Canonical Yaesu actuator contract for runtime-managed transmit effects."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from rigplane.backends.yaesu_cat.parser import format_command
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.backends.yaesu_cat.transport import (
    CatCommandRejected,
    CatTimeoutError,
    CatTransportError,
)
from rigplane.command_spec import CatCommandSpec, CivCommandSpec
from rigplane.core.exceptions import CommandError, CommandNotSupportedError
from rigplane.core.exceptions import ConnectionError as RadioConnectionError
from rigplane.core.priority_exchange import ExchangeTier
from rigplane.runtime.managed_tx_effect_lane import (
    ManagedTxActuator,
    ManagedTxEffectLane,
)
from rigplane.runtime.managed_tx_state import (
    AbortOperation,
    ActuationOperation,
    ActuationResult,
    EffectToken,
    ManagedTxEffect,
    ManagedTxRefusalReason,
    ManagedTxState,
    PttDown,
    ReleasePlan,
    TransmitOn,
    reduce_managed_tx,
)
from rigplane.rig_loader import load_rig


_RIGS_DIR = Path(__file__).parents[1] / "rigs"
_PROFILE_TEMPLATES = {
    "set_ptt": CatCommandSpec(write="ZP{state};"),
    "send_cw": CatCommandSpec(write="ZC{type}{mem};"),
    "set_tuner": CatCommandSpec(write="ZT{src}{type}{state};"),
}


def _token() -> EffectToken:
    return EffectToken(7, 3, "yaesu-actuator")


def _profile_radio(*, omit: str | None = None) -> YaesuCatRadio:
    config = load_rig(_RIGS_DIR / "ftx1.toml")
    commands = dict(config.commands)
    commands.update(_PROFILE_TEMPLATES)
    if omit is not None:
        commands.pop(omit)
    radio = YaesuCatRadio("/dev/null", profile=replace(config, commands=commands))
    radio._transport._connected = True
    radio._transport.write = AsyncMock()
    return radio


class _RadioOnTheLine:
    """A serial writer that answers each frame as scripted, send by send.

    ``script[frame]`` holds one list of ``(delay_s, reply)`` per send of that
    frame; a reply with no delay is on the line before the read begins.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        script: dict[bytes, list[list[tuple[float, bytes]]]],
    ) -> None:
        self._reader = reader
        self._script = script
        self.written: list[bytes] = []
        self.on_write: Callable[[bytes], None] | None = None

    def write(self, data: bytes) -> None:
        self.written.append(data)
        sends = self._script.get(data)
        for delay, reply in sends.pop(0) if sends else ():
            if delay:
                asyncio.get_running_loop().call_later(
                    delay, self._reader.feed_data, reply
                )
            else:
                self._reader.feed_data(reply)
        if self.on_write is not None:
            self.on_write(data)

    async def drain(self) -> None:
        return None


def _scripted_radio(
    script: dict[bytes, list[list[tuple[float, bytes]]]],
) -> tuple[YaesuCatRadio, _RadioOnTheLine]:
    """The FTX-1 profile radio over its real transport, scripted per *script*."""
    radio = YaesuCatRadio("/dev/null", profile="ftx1")
    reader = asyncio.StreamReader()
    writer = _RadioOnTheLine(reader, script)
    radio._transport._reader = reader
    radio._transport._writer = writer  # type: ignore[assignment]
    radio._transport._connected = True
    return radio, writer


def test_yaesu_radio_satisfies_managed_tx_actuator_protocol() -> None:
    assert isinstance(_profile_radio(), ManagedTxActuator)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON],
    ids=lambda operation: operation.value,
)
async def test_managed_on_uses_profile_ptt_and_propagates_currency(
    operation: ActuationOperation,
) -> None:
    radio = _profile_radio()
    radio._transport.query = AsyncMock()

    def current() -> bool:
        return True

    result = await radio.actuate(_token(), operation, is_current=current)

    assert result is ActuationResult.ACCEPTED
    radio._transport.write.assert_awaited_once_with(
        format_command(_PROFILE_TEMPLATES["set_ptt"].write, state="1"),
        is_current=current,
        tier=ExchangeTier.ORDINARY,
    )
    # MOR-2862: an ON still returns right after the write, without a read.
    radio._transport.query.assert_not_awaited()
    assert radio.radio_state.ptt is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation", [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON]
)
async def test_managed_on_defers_profile_resolution_to_write(
    operation: ActuationOperation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio = _profile_radio(omit="set_ptt")
    write = AsyncMock()
    monkeypatch.setattr(radio, "_write", write)

    def current() -> bool:
        return True

    result = await radio.actuate(_token(), operation, is_current=current)

    assert result is ActuationResult.ACCEPTED
    write.assert_awaited_once_with(
        "set_ptt",
        is_current=current,
        tier=ExchangeTier.ORDINARY,
        on_committed=None,
        state="1",
    )
    radio._transport.write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "not-cat", "no-write-template"])
async def test_profile_write_gap_has_dedicated_pre_send_command_error(
    case: str,
) -> None:
    radio = _profile_radio(omit="set_ptt")
    if case == "no-write-template":
        radio._config.commands["set_ptt"] = CatCommandSpec(read="TX;")
    elif case == "not-cat":
        radio._config.commands["set_ptt"] = CivCommandSpec(bytes=(0x1C, 0x00))

    with pytest.raises(CommandNotSupportedError) as raised:
        await radio._write("set_ptt", state="1")

    assert isinstance(raised.value, CommandError)
    radio._transport.write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["ftx1", "ft991a"])
@pytest.mark.parametrize(
    "operation", [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON]
)
@pytest.mark.parametrize("error_type", [CommandError, CatTransportError])
async def test_positive_tx_post_send_failure_is_uncertain_and_keeps_release_debt(
    profile: str, operation: ActuationOperation, error_type: type[Exception]
) -> None:
    config = load_rig(_RIGS_DIR / f"{profile}.toml")
    radio = YaesuCatRadio("/dev/null", profile=config)
    radio._transport._connected = True
    handed_frames: list[str] = []

    def fail_after_handoff(command: str, **_: object) -> None:
        handed_frames.append(command)
        raise error_type("write failed after key frame handoff")

    radio._transport.write = AsyncMock(side_effect=fail_after_handoff)
    radio._transport.query = AsyncMock()
    now = asyncio.get_running_loop().time()
    event = (
        PttDown("owner", 7, "post-send", now, None)
        if operation is ActuationOperation.PTT_ON
        else TransmitOn(7, "post-send", now, None)
    )
    keyed = reduce_managed_tx(ManagedTxState(), event)
    effect = keyed.effects[0]
    assert effect.operation is operation

    settled = await ManagedTxEffectLane(radio).settle(
        effect, deadline_monotonic=now + 1
    )

    assert handed_frames == ["TX1;"]
    radio._transport.write.assert_awaited_once()
    assert radio._transport.write.await_args.kwargs["tier"] is ExchangeTier.ORDINARY
    radio._transport.query.assert_not_awaited()
    assert settled is not None
    # A transport error after the hand-off settles UNCERTAIN. A plain
    # CommandError raised after the hand-off keeps main's REJECTED outcome
    # (the actuator's `except CommandError` arm). Either way the release stays
    # owed: the radio may be keyed, so it is force-released.
    expected = (
        ActuationResult.UNCERTAIN
        if error_type is CatTransportError
        else ActuationResult.REJECTED
    )
    assert settled.result is expected
    assert settled.refusal_reason is None
    if error_type is CatTransportError:
        assert settled.error == "write failed after key frame handoff"
    state = reduce_managed_tx(keyed.state, settled).state
    assert state.release_required
    assert state.release_plan is ReleasePlan.FORCE_RELEASE
    assert state.last_actuation is not None
    assert state.last_actuation.result is expected


@pytest.mark.asyncio
async def test_force_receive_while_disconnected_preserves_connection_error() -> None:
    radio = _profile_radio()
    radio._transport._connected = False
    radio._transport.query = AsyncMock()

    with pytest.raises(
        RadioConnectionError, match="Radio not connected — call connect\\(\\) first"
    ):
        await radio.actuate(
            _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
        )

    radio._transport.write.assert_not_awaited()
    radio._transport.query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        ActuationOperation.FORCE_RECEIVE,
        AbortOperation.STOP_CW,
        AbortOperation.STOP_TUNE,
    ],
)
async def test_release_and_abort_command_error_preserves_rejection(
    operation: ActuationOperation | AbortOperation,
) -> None:
    radio = _profile_radio()
    radio._transport.write = AsyncMock(side_effect=CommandError("write failed"))
    radio._transport.query = AsyncMock()

    result = await radio.actuate(_token(), operation, is_current=lambda: True)

    assert result is ActuationResult.REJECTED
    radio._transport.write.assert_awaited_once()
    radio._transport.query.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_receive_uses_urgent_profile_ptt_without_claiming_observation() -> (
    None
):
    radio = _profile_radio()
    radio.radio_state.ptt = True
    radio._transport.query = AsyncMock(return_value="TX0")

    def current() -> bool:
        return True

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=current
    )

    assert result is ActuationResult.ACCEPTED
    radio._transport.write.assert_awaited_once_with(
        format_command(_PROFILE_TEMPLATES["set_ptt"].write, state="0"),
        is_current=current,
        tier=ExchangeTier.FORCE_RELEASE,
    )
    # MOR-2862: the confirming read rides the unkey's own tier and
    # currency, so it is never queued behind ordinary polls.
    radio._transport.query.assert_awaited_once_with(
        "TX;", is_current=current, tier=ExchangeTier.FORCE_RELEASE
    )
    assert radio.radio_state.ptt is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("TX0", ActuationResult.ACCEPTED),
        ("TX1", ActuationResult.UNCERTAIN),
        (None, ActuationResult.UNCERTAIN),
        ("ZZ9", ActuationResult.UNCERTAIN),
    ],
    ids=["rx", "tx", "silent", "malformed"],
)
async def test_force_receive_settles_on_the_confirmed_ptt_readback(
    reply: str | None, expected: ActuationResult
) -> None:
    """MOR-2862: a Yaesu set is answered with silence, so the unkey counts
    as done only when the actuation's own read-back says receive."""
    radio = _profile_radio()
    if reply is None:
        radio._transport.query = AsyncMock(
            side_effect=CatTimeoutError("CAT read timed out", command="TX;")
        )
    else:
        radio._transport.query = AsyncMock(return_value=reply)

    def current() -> bool:
        return True

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=current
    )

    assert result is expected
    radio._transport.write.assert_awaited_once_with(
        format_command(_PROFILE_TEMPLATES["set_ptt"].write, state="0"),
        is_current=current,
        tier=ExchangeTier.FORCE_RELEASE,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second", "expected"),
    [
        ("TX0", ActuationResult.ACCEPTED),
        ("TX1", ActuationResult.UNCERTAIN),
        (CatCommandRejected("?;", command="TX;"), ActuationResult.UNCERTAIN),
        (CatTimeoutError("no reply", command="TX;"), ActuationResult.UNCERTAIN),
    ],
    ids=["rx", "still-tx", "refused-again", "silent"],
)
async def test_force_receive_reads_a_refused_readback_once_more(
    second: str | Exception, expected: ActuationResult
) -> None:
    """MOR-5649: an earlier SET's late ``?;`` refuses the readback.

    The second read decides, on the unkey's tier and currency and inside
    what is left of one read timeout; there is no third.
    """
    radio = _profile_radio()
    radio._transport.query = AsyncMock(
        side_effect=[CatCommandRejected("?;", command="TX;"), second]
    )

    def current() -> bool:
        return True

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=current
    )

    assert result is expected
    assert radio._transport.query.await_count == 2
    again = radio._transport.query.await_args_list[1]
    assert again.args == ("TX;",)
    assert again.kwargs["tier"] is ExchangeTier.FORCE_RELEASE
    assert again.kwargs["is_current"] is current
    assert 0 < again.kwargs["timeout"] <= radio._transport.timeout
    radio._transport.write.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_reply_left_by_a_refused_readback_is_not_the_next_reads() -> None:
    """MOR-5649: the ``?;`` was an earlier SET's, so both readbacks are answered.

    The first one's reply arrives behind the ``?;`` and is dropped before the
    second is sent; the command after the release gets its own answer.
    """
    radio, writer = _scripted_radio(
        {
            b"TX;": [
                [(0.0, b"?;"), (0.005, b"TX0;")],
                [(0.006, b"TX0;")],
                [(0.007, b"TX1;")],
            ]
        }
    )

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )

    assert result is ActuationResult.ACCEPTED
    assert await radio.read_ptt() is True
    assert writer.written == [b"TX0;", b"TX;", b"TX;", b"TX;"]


@pytest.mark.asyncio
async def test_a_stop_queued_behind_a_refused_readback_goes_out_before_the_next() -> (
    None
):
    """MOR-5649: the second read never holds a queued write back.

    ``TX0;`` is written first, and a stop that queues behind the refused
    readback takes the port before the second one.
    """
    radio, writer = _scripted_radio({b"TX;": [[(0.01, b"?;")], [(0.0, b"TX0;")]]})
    stops: list[asyncio.Task[None]] = []

    def queue_a_stop(frame: bytes) -> None:
        if frame == b"TX;" and not stops:
            stops.append(
                asyncio.create_task(
                    radio._transport.write("KY00;", tier=ExchangeTier.ABORT)
                )
            )

    writer.on_write = queue_a_stop

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )
    await asyncio.gather(*stops)

    assert result is ActuationResult.ACCEPTED
    assert writer.written == [b"TX0;", b"TX;", b"KY00;", b"TX;"]


@pytest.mark.asyncio
async def test_force_receive_does_not_read_again_once_the_timeout_is_spent() -> None:
    """The second read never adds to the one read timeout."""
    radio = _profile_radio()
    radio._transport._timeout = 0.0
    radio._transport.query = AsyncMock(
        side_effect=CatCommandRejected("?;", command="TX;")
    )

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )

    assert result is ActuationResult.UNCERTAIN
    radio._transport.query.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_receive_does_not_read_a_silent_readback_again() -> None:
    """Only a ``?;`` is read again: a silent radio costs one timeout, as before."""
    radio = _profile_radio()
    radio._transport.query = AsyncMock(
        side_effect=CatTimeoutError("no reply", command="TX;")
    )

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )

    assert result is ActuationResult.UNCERTAIN
    radio._transport.query.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "profile_key", "params"),
    [
        # KY P1 P2 with P2 0 = STOP (CAT 2508-C printed p.18), MOR-3678.
        (AbortOperation.STOP_CW, "send_cw", {"type": "0", "mem": "0"}),
        (
            AbortOperation.STOP_TUNE,
            "set_tuner",
            {"src": "0", "type": "0", "state": "0"},
        ),
    ],
    ids=["stop_cw", "stop_tune"],
)
async def test_managed_abort_uses_urgent_profile_command(
    operation: AbortOperation,
    profile_key: str,
    params: dict[str, str],
) -> None:
    radio = _profile_radio()

    def current() -> bool:
        return True

    result = await radio.actuate(_token(), operation, is_current=current)

    assert result is ActuationResult.ACCEPTED
    radio._transport.write.assert_awaited_once()
    call = radio._transport.write.await_args
    assert call.args == (
        format_command(_PROFILE_TEMPLATES[profile_key].write, **params),
    )
    assert call.kwargs["tier"] is ExchangeTier.ABORT
    assert call.kwargs["is_current"] is current
    if operation is AbortOperation.STOP_CW:
        # MOR-3678: the CW stop ends earlier sends only once the transport
        # lets it out (on_committed), never at issue.
        assert call.kwargs["on_committed"] == radio._end_earlier_cw_text_sends
    else:
        assert "on_committed" not in call.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "missing_profile_key"),
    [
        (ActuationOperation.FORCE_RECEIVE, "set_ptt"),
        (AbortOperation.STOP_CW, "send_cw"),
        (AbortOperation.STOP_TUNE, "set_tuner"),
    ],
    ids=["force_receive", "stop_cw", "stop_tune"],
)
async def test_missing_profile_command_refuses_before_io(
    operation: ActuationOperation | AbortOperation,
    missing_profile_key: str,
) -> None:
    radio = _profile_radio(omit=missing_profile_key)

    result = await radio.actuate(_token(), operation, is_current=lambda: True)

    assert result is ActuationResult.REJECTED
    radio._transport.write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["ftx1", "ft991a"])
@pytest.mark.parametrize(
    "operation", [ActuationOperation.PTT_ON, ActuationOperation.TRANSMIT_ON]
)
@pytest.mark.parametrize("case", ["missing", "no-write-template", "nak", "written"])
async def test_positive_tx_refusal_distinguishes_profile_gap_from_radio_reply(
    profile: str, operation: ActuationOperation, case: str
) -> None:
    config = load_rig(_RIGS_DIR / f"{profile}.toml")
    commands = dict(config.commands)
    if case == "missing":
        commands.pop("set_ptt")
    elif case == "no-write-template":
        commands["set_ptt"] = CatCommandSpec(read="TX;")
    radio = YaesuCatRadio("/dev/null", profile=replace(config, commands=commands))
    radio._transport._connected = True
    radio._transport.write = AsyncMock(
        side_effect=CatCommandRejected("?;", command="TX1;") if case == "nak" else None
    )
    radio._transport.query = AsyncMock()

    settled = await ManagedTxEffectLane(radio).settle(
        ManagedTxEffect(operation, _token()),
        deadline_monotonic=asyncio.get_running_loop().time() + 1,
    )

    assert settled is not None
    assert settled.result is (
        ActuationResult.ACCEPTED if case == "written" else ActuationResult.REJECTED
    )
    if case in ("missing", "no-write-template"):
        assert settled.refusal_reason is ManagedTxRefusalReason.OTHER
        assert settled.rejection_reason is ManagedTxRefusalReason.OTHER
        radio._transport.write.assert_not_awaited()
    else:
        radio._transport.write.assert_awaited_once()
        assert radio._transport.write.await_args.args == ("TX1;",)
        assert radio._transport.write.await_args.kwargs["tier"] is ExchangeTier.ORDINARY
        if case == "nak":
            assert settled.rejection_reason is ManagedTxRefusalReason.RADIO_REFUSED
        else:
            assert settled.error is None
            assert settled.refusal_reason is None
    radio._transport.query.assert_not_awaited()
    assert radio.radio_state.ptt is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("memory_type", "frame"), [("text", "KY00;"), ("message", "KY10;")]
)
async def test_managed_cw_abort_stops_the_profile_memory_kind(
    memory_type: str, frame: str
) -> None:
    # MOR-3678: the managed force-off / shutdown stop is a valid KY stop for
    # the memory kind send_cw_text plays, never the old "KY ;".
    config = load_rig(_RIGS_DIR / "ftx1.toml")
    config = replace(config, cw_text=replace(config.cw_text, memory_type=memory_type))
    radio = YaesuCatRadio("/dev/null", profile=config)
    radio._transport._connected = True
    radio._transport.write = AsyncMock()

    def current() -> bool:
        return True

    result = await radio.actuate(_token(), AbortOperation.STOP_CW, is_current=current)

    assert result is ActuationResult.ACCEPTED
    radio._transport.write.assert_awaited_once()
    call = radio._transport.write.await_args
    assert call.args == (frame,)
    assert call.kwargs["tier"] is ExchangeTier.ABORT
    assert call.kwargs["is_current"] is current


@pytest.mark.asyncio
async def test_managed_cw_abort_ends_earlier_sends_only_once_accepted() -> None:
    # MOR-3678 (#4317 review): issuing the stop changes nothing; only the
    # transport running on_committed (after its final currency check)
    # ends earlier sends.
    radio = _profile_radio()
    before = radio._cw_text_generation
    result = await radio.actuate(
        _token(), AbortOperation.STOP_CW, is_current=lambda: True
    )
    assert result is ActuationResult.ACCEPTED
    assert radio._cw_text_generation == before

    radio._transport.write.await_args.kwargs["on_committed"]()
    assert radio._cw_text_generation != before


@pytest.mark.asyncio
async def test_abort_mapping_alone_drives_applicability_and_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-4352 review round 1: one mapping for applicability AND actuation.

    ``abort_applicable`` and ``actuate`` must both resolve the same
    ``_ABORT_COMMANDS`` entry: redirecting the STOP_CW entry moves the
    applicability answer and the dispatched frame together, and an entry
    naming a command the profile does not declare is not applicable and
    refuses before any write. RED before the round-1 fix: ``actuate``
    hard-coded ``send_cw``, so redirecting the entry moved only the
    applicability answer while the wire kept the old command.
    """
    config = load_rig(_RIGS_DIR / "ftx1.toml")
    commands = dict(config.commands)
    commands.update(_PROFILE_TEMPLATES)
    # A second command with send_cw's parameter shape, so a redirected
    # entry still formats; only the NAME resolution is under test.
    commands["cw_halt"] = CatCommandSpec(write="ZH{type}{mem};")
    radio = YaesuCatRadio("/dev/null", profile=replace(config, commands=commands))
    radio._transport._connected = True
    radio._transport.write = AsyncMock()
    # ``supports_command`` requires a same-named callable besides the
    # declaration; the fixture reuses the real send_cw callable so the
    # redirected entry is fully supported, the way a second CW-stop
    # command on a real profile would be.
    radio.cw_halt = radio.send_cw  # type: ignore[method-assign]

    # Shipped table: STOP_CW resolves to send_cw, which the profile declares.
    assert radio.abort_applicable(AbortOperation.STOP_CW) is True
    assert (
        await radio.actuate(_token(), AbortOperation.STOP_CW, is_current=lambda: True)
        is ActuationResult.ACCEPTED
    )
    assert radio._transport.write.await_args.args == ("ZC00;",)

    # Redirect the entry: both the applicability answer (now over
    # cw_halt's declaration) and the dispatched command follow the table.
    monkeypatch.setattr(
        YaesuCatRadio,
        "_ABORT_COMMANDS",
        {
            AbortOperation.STOP_CW: "cw_halt",
            AbortOperation.STOP_TUNE: "set_tuner",
        },
    )
    assert radio.abort_applicable(AbortOperation.STOP_CW) is True
    assert (
        await radio.actuate(_token(), AbortOperation.STOP_CW, is_current=lambda: True)
        is ActuationResult.ACCEPTED
    )
    assert radio._transport.write.await_args.args == ("ZH00;",)

    # An entry naming a command the profile does not declare: not
    # applicable, and actuate refuses before any write.
    monkeypatch.setattr(
        YaesuCatRadio,
        "_ABORT_COMMANDS",
        {
            AbortOperation.STOP_CW: "undeclared_cw_stop",
            AbortOperation.STOP_TUNE: "set_tuner",
        },
    )
    assert radio.abort_applicable(AbortOperation.STOP_CW) is False
    radio._transport.write.reset_mock()
    assert (
        await radio.actuate(_token(), AbortOperation.STOP_CW, is_current=lambda: True)
        is ActuationResult.REJECTED
    )
    radio._transport.write.assert_not_awaited()
