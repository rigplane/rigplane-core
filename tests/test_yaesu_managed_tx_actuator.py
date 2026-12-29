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
from rigplane.testing.timing import VirtualClock


_RIGS_DIR = Path(__file__).parents[1] / "rigs"
_PROFILE_TEMPLATES = {
    "set_ptt": CatCommandSpec(write="ZP{state};"),
    "send_cw": CatCommandSpec(write="ZC{type}{mem};"),
    "set_tuner": CatCommandSpec(write="ZT{src}{type}{state};"),
}


def _token() -> EffectToken:
    return EffectToken(7, 3, "yaesu-actuator")


def _answered(replies: dict[str, str | Exception]) -> Callable[..., object]:
    """A transport ``query`` answering each command per *replies*.

    The entry for a command is its reply, or the exception the read raises.
    """

    async def query(command: str, **_: object) -> str:
        reply = replies[command]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return query


class _AnsweringWriter:
    """A serial writer whose every write is answered at once, as a radio's.

    Each request gets the bytes scripted for it in *answers* (none = silence),
    fed to *reader* — the transport's own — so the reply reaches the read
    behind the transport's pre-write flush, as a radio's would.
    """

    def __init__(
        self, reader: asyncio.StreamReader, answers: dict[bytes, bytes]
    ) -> None:
        self._reader = reader
        self.answers = answers
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)
        reply = self.answers.get(data, b"")
        if reply:
            self._reader.feed_data(reply)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


def _scripted_radio(
    answers: dict[bytes, bytes],
) -> tuple[YaesuCatRadio, _AnsweringWriter]:
    """The FTX-1 profile radio over its real transport, scripted per *answers*."""
    radio = YaesuCatRadio("/dev/null", profile="ftx1")
    reader = asyncio.StreamReader()
    writer = _AnsweringWriter(reader, answers)
    radio._transport._reader = reader  # type: ignore[assignment]
    radio._transport._writer = writer  # type: ignore[assignment]
    radio._transport._connected = True
    return radio, writer


def _stamp_sends(
    radio: YaesuCatRadio,
    monkeypatch: pytest.MonkeyPatch,
    on_send: Callable[[str], None] | None = None,
) -> dict[str, float]:
    """Loop time of every frame the transport sends, by command.

    *on_send* runs as each frame goes out, before its bytes do.
    """
    sent_at: dict[str, float] = {}
    raw_write = radio._transport._raw_write

    async def stamped(command: str, **kwargs: object) -> None:
        sent_at[command] = asyncio.get_running_loop().time()
        if on_send is not None:
            on_send(command)
        await raw_write(command, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(radio._transport, "_raw_write", stamped)
    return sent_at


def _force_receive(radio: YaesuCatRadio) -> asyncio.Task[ActuationResult]:
    return asyncio.create_task(
        radio.actuate(
            _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
        )
    )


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
    radio._transport.query = AsyncMock(
        side_effect=_answered({"ID;": "ID0840", "TX;": "TX0"})
    )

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
    # MOR-5649: one sync read goes first — its reply proves every earlier
    # write answered — on that same tier and currency, dropping any ``?;``
    # ahead of its reply; the readback behind it gets what the sync read
    # left of the one read timeout.
    sync, readback = radio._transport.query.await_args_list
    assert sync.args == ("ID;",)
    assert sync.kwargs == {
        "timeout": radio._transport.timeout,
        "is_current": current,
        "tier": ExchangeTier.FORCE_RELEASE,
        "discard_refusals": True,
    }
    assert readback.args == ("TX;",)
    assert readback.kwargs["is_current"] is current
    assert readback.kwargs["tier"] is ExchangeTier.FORCE_RELEASE
    assert 0 < readback.kwargs["timeout"] <= radio._transport.timeout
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
    radio._transport.query = AsyncMock(
        side_effect=_answered(
            {
                "ID;": "ID0840",
                "TX;": CatTimeoutError("CAT read timed out", command="TX;")
                if reply is None
                else reply,
            }
        )
    )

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
    "raised",
    [
        CatTimeoutError(
            "Read timeout (1.0s) waiting for ';' terminator", command="ID;"
        ),
        CatTransportError("Read failed: port gone"),
    ],
    ids=["timeout", "transport-error"],
)
async def test_force_receive_whose_sync_read_raises_is_uncertain_without_reading_ptt(
    raised: Exception,
) -> None:
    """MOR-5649: a sync read that raises ends the actuation as UNCERTAIN
    right there — the ``TX;`` readback is never sent, so a radio that
    answers nothing costs one read timeout, not two."""
    radio = _profile_radio()
    radio._transport.query = AsyncMock(side_effect=_answered({"ID;": raised}))

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )

    assert result is ActuationResult.UNCERTAIN
    radio._transport.query.assert_awaited_once()
    assert radio._transport.query.await_args.args == ("ID;",)


@pytest.mark.asyncio
async def test_force_receive_without_an_id_read_in_the_profile_reads_back_as_before() -> (
    None
):
    radio = _profile_radio(omit="get_id")
    radio._transport.query = AsyncMock(return_value="TX0")

    result = await radio.actuate(
        _token(), ActuationOperation.FORCE_RECEIVE, is_current=lambda: True
    )

    assert result is ActuationResult.ACCEPTED
    radio._transport.query.assert_awaited_once()
    assert radio._transport.query.await_args.args == ("TX;",)


@pytest.mark.asyncio
async def test_force_receive_syncs_the_line_with_an_id_read_before_the_readback() -> (
    None
):
    """MOR-5649: a ``?;`` an earlier SET left on the line is not the readback's.

    The sync read (``ID;``) drops it; its reply proves every answer to the
    writes before it has been read, and the ``TX;`` behind it reads the
    radio's real state.
    """
    radio, writer = _scripted_radio({b"ID;": b"?;ID0840;", b"TX;": b"TX0;"})

    async with VirtualClock.on_running_loop() as clock:
        settled = _force_receive(radio)
        await clock.elapse_until(
            settled.done, limit=2.0, description="the release to settle"
        )

    assert await settled is ActuationResult.ACCEPTED
    assert writer.written == [b"TX0;", b"ID;", b"TX;"]
    assert radio._transport.stats.errors == 0, "the dropped '?' was counted"
    assert radio._transport.stats.stale_lines_skipped == 1


@pytest.mark.asyncio
async def test_force_receive_does_not_parse_the_id_reply() -> None:
    # The reply's arrival is the whole evidence; its value is not read.
    radio, writer = _scripted_radio({b"ID;": b"IDzz;", b"TX;": b"TX0;"})

    async with VirtualClock.on_running_loop() as clock:
        settled = _force_receive(radio)
        await clock.elapse_until(
            settled.done, limit=2.0, description="the release to settle"
        )

    assert await settled is ActuationResult.ACCEPTED
    assert writer.written == [b"TX0;", b"ID;", b"TX;"]


@pytest.mark.asyncio
async def test_a_release_the_radio_never_answers_ends_after_one_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, writer = _scripted_radio({b"TX;": b"TX0;"})  # ID; is never answered
    timeout = radio._transport.timeout

    async with VirtualClock.on_running_loop() as clock:
        sent_at = _stamp_sends(radio, monkeypatch)
        settled = _force_receive(radio)
        await clock.elapse_until(
            settled.done, limit=2 * timeout, description="the release to settle"
        )
        held_s = clock.now - sent_at["ID;"]

    assert await settled is ActuationResult.UNCERTAIN
    assert writer.written == [b"TX0;", b"ID;"], (
        "the TX; readback was sent behind a sync read nothing answered"
    )
    assert held_s == pytest.approx(timeout, abs=1e-6), (
        f"the port was held {held_s:.3f}s of virtual time, not one {timeout}s read timeout"
    )


@pytest.mark.asyncio
async def test_a_stop_queued_behind_a_silent_release_goes_out_within_one_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The port is held no longer than the one ``TX;`` readback held it.

    A radio that answers nothing: the release's sync read ends at its one
    read timeout, and a CW stop queued behind it — the full release's own
    order — goes out on the wire right then.
    """
    radio, writer = _scripted_radio({b"TX;": b"TX0;"})
    timeout = radio._transport.timeout

    async with VirtualClock.on_running_loop() as clock:
        sent_at = _stamp_sends(radio, monkeypatch)
        release = _force_receive(radio)
        await clock.elapse_until(
            lambda: "ID;" in sent_at,
            limit=timeout,
            description="the sync read to go out",
        )
        stop = asyncio.create_task(
            radio.actuate(_token(), AbortOperation.STOP_CW, is_current=lambda: True)
        )
        await clock.elapse_until(
            lambda: release.done() and stop.done(),
            limit=2 * timeout,
            description="the release and the queued stop to settle",
        )
        held_s = sent_at["KY00;"] - sent_at["ID;"]

    assert await release is ActuationResult.UNCERTAIN
    assert await stop is ActuationResult.ACCEPTED
    assert writer.written == [b"TX0;", b"ID;", b"KY00;"]
    assert held_s == pytest.approx(timeout, abs=1e-6), (
        f"the stop waited {held_s:.3f}s of virtual time behind the release, "
        f"not one {timeout}s read timeout"
    )


@pytest.mark.asyncio
async def test_a_slow_id_answer_then_a_silent_readback_ends_within_one_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ID;`` and ``TX;`` share the one read timeout the ``TX;`` readback
    had: a slow ``ID;`` answer leaves the silent readback only the rest."""
    radio, writer = _scripted_radio({})  # nothing answered at once; TX; never
    transport = radio._transport
    reader = transport._reader
    assert reader is not None
    timeout = transport.timeout
    late = timeout * 0.6

    async with VirtualClock.on_running_loop() as clock:
        loop = asyncio.get_running_loop()

        def answer_id_late(command: str) -> None:
            if command == "ID;":
                loop.call_later(late, reader.feed_data, b"ID0840;")

        sent_at = _stamp_sends(radio, monkeypatch, on_send=answer_id_late)
        settled = _force_receive(radio)
        await clock.elapse_until(
            settled.done, limit=2 * timeout, description="the release to settle"
        )
        readback_s = clock.now - sent_at["ID;"]

    assert await settled is ActuationResult.UNCERTAIN
    assert writer.written == [b"TX0;", b"ID;", b"TX;"]
    assert sent_at["TX;"] - sent_at["ID;"] == pytest.approx(late, abs=1e-6), (
        "the readback did not wait for the sync read's reply"
    )
    assert readback_s == pytest.approx(timeout, abs=1e-6), (
        f"ID; and TX; together took {readback_s:.3f}s of virtual time, not one "
        f"{timeout}s read timeout"
    )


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
