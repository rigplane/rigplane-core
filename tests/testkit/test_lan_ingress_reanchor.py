"""MOR-4416: LAN ordered ingress re-anchors after a sequence-numbering jump.

Through the real LAN stack (``IcomRadio`` + ``IcomCivTransport``) against the
testkit simulator: the first numbered CI-V packet a fresh client sees carries
a number far ahead of the stream that follows (``civ_tx_seq_jump`` — the
owner's IC-705 field log, a number from the session that just ended). Every
fresh packet behind that anchor must not drop forever: after a run longer
than the reorder window the transport re-anchors onto the live stream and
CI-V answers reach the parser — long before the radio's counter could pass
the stale anchor and before the 60 s CI-V data watchdog fires.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from rigplane.commands import CONTROLLER_ADDR, parse_frequency_response
from rigplane.core.radio_protocol import RadioIdentity, RadioIdentityStatus
from rigplane.core.transport import REORDER_WINDOW
from rigplane.core.tx_safety import RadioTx
from rigplane.radio import IcomRadio
from rigplane.runtime._connection_state import RadioConnectionState
from rigplane.testing.timing import await_until

from rigplane_testkit.icom import MockIcomRadio

from _perf_helpers import fast_connect
from testkit.ic705_fakes import ic705_lan_fake
from testkit.ic7610_fakes import ic7610_lan_fake

pytestmark = pytest.mark.timeout(90)

_REALTIME = pytest.mark.realtime(reason="real UDP simulator, real reconnect timing")

# Far ahead of any live stream, like the ~20000-ahead number in the field log.
_JUMP = 20000
# The simulator streams unsolicited freq reports fast so the behind-run that
# triggers the re-anchor builds in well under a second.
_STREAM_INTERVAL_S = 0.002
# Generous outer bound: re-anchor (~1 s of stream) plus the identity re-read
# backoff must finish long before the 60 s CI-V data watchdog could fire.
_READY_DEADLINE_S = 20.0
# Marker frequency for the directed-reply proof: nothing on the wire has
# carried it before the read, so only the requested reply can return it.
_MARKER_HZ = 7_123_456


def _sim(factory, **kw) -> MockIcomRadio:
    return factory(
        single_owner=True,
        keepalive_hold_s=30.0,
        civ_tx_seq_jump=_JUMP,
        unsolicited_civ=True,
        unsolicited_interval_s=_STREAM_INTERVAL_S,
        **kw,
    )


def _handshake_facts(sim: MockIcomRadio, radio: IcomRadio) -> str:
    """Why a connect stalled: the simulator's control-port trail, the client's token.

    The trail says which side went quiet: a conninfo the simulator never
    shows never reached it, one it shows as ignored for a retired token
    followed a logout it processed late, and one it answered says the reply
    was lost or the wait itself was stalled (MOR-6908).
    """
    trail = sim.control_events
    t0 = trail[0][0] if trail else 0.0
    ctrl = radio._ctrl_transport  # noqa: SLF001
    token = radio._token  # noqa: SLF001
    retired = token in sim._retired_tokens  # noqa: SLF001
    queued = ctrl._packet_queue.qsize()  # noqa: SLF001
    lines = [f"  t={at - t0:8.3f}s  {text}" for at, text in trail]
    lines.append(
        f"client token=0x{token:08X} retired={retired} "
        f"sim token=0x{sim.token:08X} logins={sim.login_count} "
        f"busy_rejects={sim.busy_rejects} ctrl_rx={ctrl.rx_packet_count} "
        f"ctrl_queued={queued}"
    )
    return "\n".join(["simulator control-port trail (t=0 at its first event):", *lines])


async def _wait_connected(radio: IcomRadio, *, reanchored: bool = False) -> None:
    """Wait for CONNECTED and radio readiness, and optionally ingress re-anchor.

    Under ``fast_connect()``, the 0.3 s post-open sleep before ``_flush_queue``
    is skipped, leaving only a 10 ms flush window. If the jumped-ahead open
    marker arrives after that flush, ``_civ_rx_loop`` marks ``radio_ready``
    before the transport has re-anchored onto the live stream (while behind
    packets are still being dropped as duplicates). Tests with a numbering jump
    wait for ``rx_order_stats.reanchored >= 1`` explicitly.
    """
    await await_until(
        lambda: (
            radio.conn_state is RadioConnectionState.CONNECTED
            and radio.radio_ready
            and (
                not reanchored
                or (
                    radio._civ_transport is not None  # noqa: SLF001
                    and radio._civ_transport.rx_order_stats.reanchored >= 1  # noqa: SLF001
                )
            )
        ),
        timeout=_READY_DEADLINE_S,
        interval=0.05,
        description=(
            "radio CONNECTED and CI-V ingress re-anchored"
            if reanchored
            else "radio CONNECTED and ready"
        ),
    )


@pytest.mark.parametrize(
    "factory, model",
    [(ic705_lan_fake, "IC-705"), (ic7610_lan_fake, "IC-7610")],
    ids=["ic705", "ic7610"],
)
@_REALTIME
async def test_stale_high_first_packet_reanchors_and_civ_answers(
    factory, model: str
) -> None:
    sim = _sim(factory)
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    try:
        with fast_connect():
            await asyncio.wait_for(radio.connect(), 10.0)
            await _wait_connected(radio, reanchored=True)
            transport = radio._civ_transport  # noqa: SLF001
            assert transport is not None
            # Freeze drift before setting this simulator's marker. Read the
            # directed CI-V response itself so the cache cannot answer.
            sim.stall_for(10.0)
            sim.set_frequency(_MARKER_HZ)
            response = await asyncio.wait_for(radio.send_civ(0x03), 5.0)
        assert response is not None
        assert response.to_addr == CONTROLLER_ADDR
        assert parse_frequency_response(response) == _MARKER_HZ
        stats = transport.rx_order_stats
        assert stats.reanchored == 1
        # The run up to the window still counts as duplicates — bounded, not
        # the thousands the field log showed.
        assert stats.duplicate <= REORDER_WINDOW
    finally:
        # MOR-4447: every teardown step runs even when an earlier one
        # raises — a failing disconnect must not strand the simulator.
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()


@pytest.mark.parametrize(
    "factory, model",
    [(ic705_lan_fake, "IC-705"), (ic7610_lan_fake, "IC-7610")],
    ids=["ic705", "ic7610"],
)
@_REALTIME
async def test_reconnect_within_15s_after_clean_disconnect_answers_promptly(
    factory, model: str
) -> None:
    """A clean disconnect, then a new client within 15 s whose first packet
    still carries the previous session's numbering: CI-V answers promptly."""
    sim = _sim(factory)
    await sim.start()
    first = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    second = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    try:
        with fast_connect():
            await asyncio.wait_for(first.connect(), 10.0)
            await _wait_connected(first, reanchored=True)
            await first.disconnect()
            assert first.conn_state is RadioConnectionState.DISCONNECTED
            # The logout is UDP datagrams: the simulator handles them when
            # they are delivered, not when ``disconnect()`` returns. A login
            # that reaches the radio first is issued the token the logout
            # then retires, and the simulator ignores every later conninfo
            # of that client. The premise is a radio that has let the first
            # client go, so wait for that (MOR-6908).
            released = await asyncio.wait_for(sim.wait_session_released(), 5.0)
            assert released in MockIcomRadio.CLIENT_END_REASONS, released

            # The new client connects at once (well within 15 s); the radio's
            # open marker again carries a jumped-ahead number.
            try:
                await asyncio.wait_for(second.connect(), 10.0)
            except TimeoutError:
                # Keep the timeout's own traceback: it names where connect() waited.
                raise AssertionError(_handshake_facts(sim, second))
            await _wait_connected(second, reanchored=True)
            freq = await asyncio.wait_for(second.get_freq(), 5.0)
        assert freq > 0
        stats = second._civ_transport.rx_order_stats  # noqa: SLF001
        assert stats.reanchored == 1
        assert stats.duplicate <= REORDER_WINDOW
    finally:
        # MOR-4447: every teardown step runs even when an earlier one
        # raises — a failing disconnect must not strand the simulator.
        with contextlib.suppress(Exception):
            await second.disconnect()
        with contextlib.suppress(Exception):
            await first.disconnect()  # idempotent; covers a failed first leg
        await sim.stop()


@pytest.mark.parametrize(
    "factory, model",
    [(ic705_lan_fake, "IC-705"), (ic7610_lan_fake, "IC-7610")],
    ids=["ic705", "ic7610"],
)
@_REALTIME
async def test_forward_wrapping_open_marker_reanchors_without_phantom_loss(
    factory, model: str
) -> None:
    # _wrap_civ shifts only the marker: the next real sequence advances by
    # (1 - 45000) & 0xFFFF = 20537, a forward jump across the uint16 wrap.
    sim = factory(
        single_owner=True,
        keepalive_hold_s=30.0,
        civ_tx_seq_jump=45000,
        unsolicited_civ=True,
        unsolicited_interval_s=_STREAM_INTERVAL_S,
    )
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    try:
        with fast_connect():
            await asyncio.wait_for(radio.connect(), 10.0)
            await _wait_connected(radio, reanchored=True)
            freq = await asyncio.wait_for(radio.get_freq(), 5.0)
        assert radio.conn_state is RadioConnectionState.CONNECTED
        assert radio.radio_ready
        assert freq > 0
        stats = radio._civ_transport.rx_order_stats  # noqa: SLF001
        assert stats.reanchored == 1
        assert stats.lost == 0
    finally:
        # MOR-4447: every teardown step runs even when an earlier one
        # raises — a failing disconnect must not strand the simulator.
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()


@pytest.mark.parametrize(
    "factory, model",
    [(ic705_lan_fake, "IC-705"), (ic7610_lan_fake, "IC-7610")],
    ids=["ic705", "ic7610"],
)
@_REALTIME
async def test_contiguous_burst_loss_stays_visible_and_civ_answers(
    factory, model: str, caplog: pytest.LogCaptureFixture
) -> None:
    from rigplane_testkit.icom.faults import FaultPlan, FaultRule

    sim = factory(
        single_owner=True,
        keepalive_hold_s=30.0,
        unsolicited_civ=True,
        unsolicited_interval_s=_STREAM_INTERVAL_S,
    )
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    try:
        with fast_connect():
            await asyncio.wait_for(radio.connect(), 10.0)
            await _wait_connected(radio)
            transport = radio._civ_transport  # noqa: SLF001
            before = transport.rx_order_stats
            rule = FaultRule(drop_probability=1.0, max_packets=119)
            sim.fault_plan = FaultPlan(civ_to_client=rule)
            await await_until(
                lambda: rule.dropped == 119,
                timeout=5.0,
                interval=0.01,
                description="contiguous CI-V outage injected",
            )
            await await_until(
                lambda: transport.rx_order_stats != before,
                timeout=5.0,
                interval=0.01,
                description="live stream resumes after the outage",
            )
            freq = await asyncio.wait_for(radio.get_freq(), 5.0)
        assert freq > 0
        stats = transport.rx_order_stats
        assert 50 <= stats.lost - before.lost <= 119
        assert stats.reanchored == before.reanchored
        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.name == "rigplane.core.transport" and r.levelno >= 30
        ]
        assert len(warnings) == 1
        assert warnings[0].startswith(
            f"CI-V burst loss {stats.lost - before.lost} packets "
        )
        assert not transport.rx_missing
        assert not transport._rx_held
    finally:
        # MOR-4447: every teardown step runs even when an earlier one
        # raises — a failing disconnect must not strand the simulator.
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()


@pytest.mark.parametrize(
    "factory, model",
    [(ic705_lan_fake, "IC-705"), (ic7610_lan_fake, "IC-7610")],
    ids=["ic705", "ic7610"],
)
@_REALTIME
async def test_radio_ready_waits_for_ingress_reanchor_with_delayed_open_marker(
    factory, model: str
) -> None:
    """MOR-5644: radio_ready stays False until CI-V ingress has re-anchored.

    With a delayed jumped-ahead open marker (~25 ms) and a realistic stream
    rate (~6.5 ms/pkt, ~1.66 s to cross REORDER_WINDOW=256), the first
    get_freq right after radio_ready becomes True must succeed without its
    reply being dropped during the behind-run.
    """
    sim = factory(
        single_owner=True,
        keepalive_hold_s=30.0,
        civ_tx_seq_jump=_JUMP,
        open_marker_delay_s=0.025,
        unsolicited_civ=True,
        unsolicited_interval_s=0.0065,
    )
    await sim.start()
    first = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        timeout=0.5,
    )
    second = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model=model,
        # Allow slow simulator streams to re-anchor before the identity probe.
        timeout=30.0,
    )
    identity_probes: list[tuple[bool, RadioIdentity | None]] = []
    orig_probe = second.probe_connection_identity

    async def _record_identity_probe() -> bool:
        answered = await orig_probe()
        identity_probes.append((answered, second.connection_identity))
        return answered

    ptt_probes: list[bool] = []
    orig_ptt_probe = second._managed_tx_provider_answers_ptt  # noqa: SLF001

    async def _record_ptt_probe() -> bool:
        answered = await orig_ptt_probe()
        ptt_probes.append(answered)
        return answered

    second.probe_connection_identity = _record_identity_probe  # type: ignore[method-assign]
    second._managed_tx_provider_answers_ptt = _record_ptt_probe  # type: ignore[method-assign]  # noqa: SLF001
    try:
        with fast_connect():
            await asyncio.wait_for(first.connect(), 10.0)
            await _wait_connected(first)
            await first.disconnect()
            assert first.conn_state is RadioConnectionState.DISCONNECTED

        await asyncio.wait_for(second.connect(), 60.0)
        transport = second._civ_transport  # noqa: SLF001
        assert transport is not None
        assert second.conn_state is RadioConnectionState.CONNECTED
        assert second.radio_ready is True
        # The first identity probe and the managed-TX PTT read must both
        # answer during the production startup connect() sequence, not be
        # dropped mid-reanchor and masked by a later background retry.
        assert len(identity_probes) == 1
        first_probe_answered, first_probe_identity = identity_probes[0]
        assert first_probe_answered is True
        assert first_probe_identity is not None
        assert first_probe_identity.status not in (
            RadioIdentityStatus.CHECKING,
            RadioIdentityStatus.NO_RESPONSE,
        )
        assert first_probe_identity.answered_id is not None
        assert second.connection_identity == first_probe_identity
        assert second.managed_tx is not None
        assert ptt_probes == [True]
        assert second.tx_snapshot is not None
        assert second.tx_snapshot.provider_ready is True
        assert second.tx_snapshot.radio_tx is RadioTx.OFF
        assert not transport.ingress_reanchoring
        assert transport.rx_order_stats.reanchored >= 1
        sim.stall_for(10.0)
        sim.set_frequency(_MARKER_HZ)
        response = await asyncio.wait_for(second.send_civ(0x03), 5.0)
        freq = await asyncio.wait_for(second.get_freq(), 5.0)
        assert response is not None
        assert response.to_addr == CONTROLLER_ADDR
        assert parse_frequency_response(response) == _MARKER_HZ
        assert freq > 0
        stats = transport.rx_order_stats
        assert stats.reanchored >= 1
        assert stats.duplicate <= REORDER_WINDOW
    finally:
        with contextlib.suppress(Exception):
            await second.disconnect()
        with contextlib.suppress(Exception):
            await first.disconnect()
        await sim.stop()


@_REALTIME
async def test_ordinary_near_duplicates_do_not_drop_radio_ready_on_connect() -> None:
    """MOR-5644: two ordinary near-duplicate packets must not suppress radio_ready.

    After a valid identity reply during connect(), replaying two recent packets
    within REORDER_WINDOW on the CI-V stream must leave ingress_reanchoring
    False, radio_ready True, and the connection up.
    """
    sim = ic705_lan_fake(
        single_owner=True,
        keepalive_hold_s=30.0,
        unsolicited_civ=False,
    )
    await sim.start()
    radio = IcomRadio(
        "127.0.0.1",
        port=sim.control_port,
        username="testuser",
        password="testpass",
        model="IC-705",
        timeout=0.5,
    )
    orig_probe = radio.probe_connection_identity
    replayed_seqs: list[int] = []

    async def _probe_then_replay_near_duplicates() -> bool:
        answered = await orig_probe()
        assert answered is True
        transport = radio._civ_transport  # noqa: SLF001
        assert transport is not None
        nxt = transport._rx_next  # noqa: SLF001
        assert nxt is not None
        # Replay two distinct old sequence numbers well inside REORDER_WINDOW.
        for offset in (2, 1):
            old_seq = (nxt - offset) & 0xFFFF
            replayed_seqs.append(old_seq)
            pkt = bytearray(21)
            pkt[0:4] = (21).to_bytes(4, "little")
            pkt[4:6] = (0x00).to_bytes(2, "little")
            pkt[6:8] = old_seq.to_bytes(2, "little")
            pkt[8:12] = transport.remote_id.to_bytes(4, "little")
            pkt[12:16] = transport.my_id.to_bytes(4, "little")
            transport._handle_packet(bytes(pkt))  # noqa: SLF001
        # Immediately after two ordinary near duplicates, readiness must not drop.
        assert not transport.ingress_reanchoring
        assert radio.radio_ready is True
        return answered

    radio.probe_connection_identity = _probe_then_replay_near_duplicates  # type: ignore[method-assign]
    try:
        with fast_connect():
            await asyncio.wait_for(radio.connect(), 10.0)
        transport = radio._civ_transport  # noqa: SLF001
        assert transport is not None
        assert len(replayed_seqs) == 2
        assert radio.conn_state is RadioConnectionState.CONNECTED
        assert radio.radio_ready is True
        assert not transport.ingress_reanchoring
    finally:
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await sim.stop()
