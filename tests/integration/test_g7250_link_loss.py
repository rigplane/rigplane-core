"""MOR-6505: G7250 link-loss rows while transmitting.

The same subject as ``test_tx_under_fault_matrix.py`` (the IC-7610
TX-under-fault matrix) for the Xiegu G7250: what Core (the station)
does when the link to a G7250 is lost mid-transmission, over LAN in
wfview network mode and over USB serial.

The LAN stack is the production stack (``WebServer`` + ``RigctldServer``
+ managed-TX authority over ``IcomRadio`` model G7250) over
``MockIcomRadio`` with the recorded wfview knobs. The serial stack is
the same production servers over ``XieguSerialRadio`` on the
``CivSerialFake``. Every test keys once through the page WebSocket and
once through rigctld ``T 1``.

Rows:

1. every port cut both ways while keyed, the radio holds TX: while the
   link is cut the simulator stays keyed, the managed-transmit document
   never claims a clean receive, and a new key is refused; after the
   return the first PTT write is OFF, no ON is written, the simulator
   ends in receive, and a new press works afterwards;
1b. a long cut with ``ptt_on_session_loss="hold"`` (the recorded
   real-radio shape): the simulator drops the held session itself
   while still keyed; after the return the first PTT write is OFF,
   nothing keys, and a new press works afterwards;
2. the same cut, and the first OFF after the return is lost too: OFF is
   sent again until the radio reads receive;
3. the same cut with ``ptt_on_session_loss="release"``, held until the
   simulator drops the session and releases its own key with no OFF on
   the wire: nothing keys after the return;
4. only the audio port cut while keyed, control and CI-V alive: the
   user's OFF goes out only once the outage is observable and still
   reaches the radio within 1 s, and the return is proven by an audio
   frame produced after the silence ended, so no PTT ON is written;
5. the echo of our own OFF arrives but the radio stays keyed (MOR-7035,
   pin: ``test_civ_write_echo_lan.py`` echo-stays-keyed): 5a pins the echo
   moment itself (strict xfail); 5 the rest once a real read arrived (no
   clean receive while keyed); 5b the next OFF lands; 5c the TOT sends OFF
   at the original deadline (5b and 5c strict xfail, MOR-7023 parked).
6. USB serial: the device stops answering and then disappears while
   keyed, then returns — same assertions as row 1.

The G7250 has been keyed on the bench (2026-12-24, MOR-6459), but never
with its link cut, so the session-loss PTT behaviour is UNRECORDED and
rows 1-3 cover both ``ptt_on_session_loss`` values the
way the IC-7610 matrix does.

FAKE RADIOS ONLY — the simulator and the serial fake; nothing here can
key a real radio. Assertions pin the required behaviour; a row that
fails on current code is a product defect, never a reason to weaken the
row.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
import warnings
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

# Make tests/ importable from tests/integration/.
sys.path.insert(0, str(Path(__file__).parent.parent))

# All tests in this module use MockIcomRadio / CivSerialFake and require
# no real hardware.
pytestmark = pytest.mark.mock_integration

from rigplane.backends.ic705.serial import XieguSerialRadio  # noqa: E402
from rigplane.backends.icom7610.drivers.serial_civ_link import (  # noqa: E402
    SerialCivLink,
)
from rigplane.core.tx_observation import (  # noqa: E402
    OBSERVED_PTT_PATH,
    project_observed_ptt,
)
from rigplane.profiles import get_radio_profile  # noqa: E402
from rigplane.radio import IcomRadio  # noqa: E402
from rigplane.runtime._control_phase import ControlPhaseRuntime  # noqa: E402
from rigplane.runtime.managed_tx_authority import ReleaseVerdict  # noqa: E402
from rigplane.runtime.managed_tx_config import (  # noqa: E402
    ManagedTxTotConfigStore,
)
from rigplane.testing.timing import await_until  # noqa: E402
from rigplane.web.managed_tx_view import build_managed_tx_view  # noqa: E402
from rigplane_testkit.icom import (  # noqa: E402
    FaultPlan,
    FaultRule,
    MockIcomRadio,
)
from rigplane_testkit.serial import CivSerialFake  # noqa: E402
from rigplane_testkit.sim.serve import (  # noqa: E402
    DEFAULT_KEEPALIVE_HOLD_S,
)
from test_tx_under_fault_matrix import (  # noqa: E402
    _GATE_TIMEOUT_S,
    _KEY_DEADLINE_S,
    _LEASE_BUDGET_S,
    _LINK_FAULT_TOT_S,
    _ONE_RECOVERY_ROUND_S,
    _RECONNECT_DELAY_S,
    _RECONNECT_MAX_DELAY_S,
    _RigctldKeyClient,
    _SETTLE_S,
    _Stack,
    _WATCHDOG_TIMEOUT_S,
    _http_json,
    _serve_radio,
    _tear_down_stack,
    _wait_ptt,
    _wait_ptt_observed,
    _wait_recovered,
    _wait_released,
    _WsKeyClient,
)

_LaneClient = _WsKeyClient | _RigctldKeyClient

# A CI-V PTT-OFF frame tail (``1C 00 00`` + ``FD``), matched against the
# whole CI-V-port datagram the way ``_PTT_ON_END`` is in the matrix.
_PTT_OFF_END = bytes.fromhex("1c0000fd")

# How long the audio-port silence lasts in row 4: covers the sub-second
# unkey with margin, then lapses on its own so the return is observed.
_AUDIO_CUT_S = 3.0

# Row 4 needs more post-silence frames than every downstream buffer can
# hold combined: the 64-packet subscriber queue (audio/bus.py
# _DEFAULT_QUEUE_SIZE) plus the jitter buffer hard cap of depth * 4 = 20
# (audio/lan_stream.py JitterBuffer, default depth 5).
_POST_SILENCE_FRAMES = 85


# The time limit of row 5c: long enough for the 1 s release verdict to fall
# well inside its first half.
_KEPT_KEY_TOT_S = 8.0

# How long the held session survives the cut in row 3: seconds, not the
# recorded ~85 s hold, so the row waits out the simulator's own session
# drop instead of restoring the link early.
_ROW3_SESSION_HOLD_S = 5.0

# How long row 3 waits for the client to reclaim the dropped session
# after the return: the simulator retires the token epoch at the drop,
# but a client whose CI-V stream rebuilds against the owner-less
# simulator stays CONNECTED on the stale token (MOR-5272) — only the
# next periodic renewal meets the recorded reject and escalates to a
# fresh login (MOR-3703) — plus one recovery round for that login.
_ROW3_RECOVERY_BUDGET_S = (
    ControlPhaseRuntime.TOKEN_RENEWAL_INTERVAL + _ONE_RECOVERY_ROUND_S
)

# Quiet window proving the row-4 outage is really observable: about 25
# missed bursts at the recorded 20 ms RX cadence.
_AUDIO_OUTAGE_QUIET_S = 0.5

# How late the row-5c automatic OFF may land past the key-plus-TOT
# deadline on a loaded CI host (loop-timer slop plus one slow poll
# round, the file's usual +2.0 margin style); past it the row fails.
_KEPT_KEY_DEADLINE_TOL_S = 2.0


class _PinnedDefect(AssertionError):
    """The one intended failure of each strict-xfail row (5a, 5b, 5c).

    Raised only at the single assertion that pins the defect; every
    other assert in those rows stays a plain ``AssertionError`` (direct
    or via the matrix ``_wait_*`` helpers), so a broken set-up fails
    the run as a real failure instead of counting as the expected one.
    """


async def _stand_up_g7250_lan_stack(
    tmp_path: Path,
    *,
    loss: str,
    tot_seconds: float = _LINK_FAULT_TOT_S,
    keepalive_hold_s: float = DEFAULT_KEEPALIVE_HOLD_S,
) -> _Stack:
    """The production LAN stack over the G7250 wfview-mode simulator.

    Same shape as the matrix ``_stand_up_stack`` but for the G7250: the
    client is built for model G7250 and the simulator carries the
    recorded wfview knobs, each commented with the fact it stands for.
    ``keepalive_hold_s`` shortens the recorded dead-session hold for a
    row that waits out the expiry (row 3); every other row keeps it.
    """
    config_path = tmp_path / "managed-tx.json"
    ManagedTxTotConfigStore(config_path).set_timeout_seconds(tot_seconds)
    profile = get_radio_profile("G7250")
    sim = MockIcomRadio(
        # 0xA0: over LAN only 0xA0 answers (rigs/g7250.toml, LIVE G7250
        # LAN 2026-11-13 MOR-4436).
        radio_addr=profile.civ_addr,
        single_owner=True,
        stateful_ptt=True,
        ptt_on_session_loss=loss,
        unsolicited_civ=False,
        # wfview network mode (recorded G7250 fw V1.0.1, MOR-4436): AYT
        # draws a ping REQUEST, every SET is echo-confirmed, and no
        # separate LAN echo is sent (that duplicate is recorded IC-7610
        # behaviour, not the G7250's).
        substream_discovery="ping",
        write_confirmation="echo",
        lan_civ_echo=False,
        # 05 <freq> is confirmed but NOT applied; only 25 00 moves the
        # frequency (testkit/test_sim_wfview_mode.py).
        ignored_civ_commands={(0x05, None)},
        # Absolute A/B selectors over LAN (LIVE G7250 LAN, MOR-5463;
        # rigs/g7250.toml [vfo] readback_by_transport lan=absolute).
        vfo_ab=True,
        absolute_vfo_selectors=True,
        # The wfview audio port exists so row 4 can cut it.
        enable_audio=True,
        # The recorded dead-session hold (~85 s, MOR-5288), not the
        # 2.0 s test instrument; row 3 shortens it to wait out the
        # expiry without testing the hold itself.
        keepalive_hold_s=keepalive_hold_s,
    )
    # Recorded 19 00 answer (MOR-4436), as in the G7250 LAN journey.
    sim.model_id = b"\xa0"
    try:
        await sim.start()
        radio = IcomRadio(
            host="127.0.0.1",
            port=sim.control_port,
            username="testuser",
            password="testpass",
            timeout=5.0,
            model="G7250",
            auto_reconnect=True,
            reconnect_delay=_RECONNECT_DELAY_S,
            reconnect_max_delay=_RECONNECT_MAX_DELAY_S,
            watchdog_timeout=_WATCHDOG_TIMEOUT_S,
        )
        # Production idle watchdog: the data watchdog finds the cut
        # first (the matrix hold row does the same).
        radio._watchdog_timeout = 30.0
        return await _serve_radio(sim, radio, config_path)
    except BaseException:
        with contextlib.suppress(Exception):
            await sim.stop()
        raise


async def _stand_up_g7250_serial_stack(
    tmp_path: Path,
) -> tuple[_Stack, CivSerialFake, list[bool]]:
    """The production serial stack over a G7250 USB-serial fake.

    Same servers as the LAN stack over ``XieguSerialRadio`` (the G7250
    command set comes from its own profile) on ``CivSerialFake``. The
    profile declares no ``[identity].expected_ids``, so the fake takes
    its token explicitly: the recorded 19 00 answer ``b"\\xa0"``
    (MOR-4436), the same token the G7250 operator-control fake uses.
    ``opens`` records every device open attempt (``False`` = failed).
    """
    config_path = tmp_path / "managed-tx.json"
    ManagedTxTotConfigStore(config_path).set_timeout_seconds(_LINK_FAULT_TOT_S)
    fake = CivSerialFake(model="G7250", model_id=b"\xa0")
    opens: list[bool] = []
    real_open = fake.open_serial_connection

    async def recorded(*args: Any, **kwargs: Any) -> Any:
        try:
            connection = await real_open(*args, **kwargs)
        except Exception:
            opens.append(False)
            raise
        opens.append(True)
        return connection

    # Synthetic node name; no real path is opened (as in the
    # link-returns-in-drain rows).
    link = SerialCivLink(device="civ-serial-fake", open_serial_connection=recorded)
    radio = XieguSerialRadio(
        device="civ-serial-fake",
        model="G7250",
        civ_link=link,
        _enumerate_serial_ports_fn=lambda: [],
    )
    return await _serve_radio(fake, radio, config_path), fake, opens


# ---------------------------------------------------------------------------
# Lane and document helpers
# ---------------------------------------------------------------------------


async def _connect_lane(stack: _Stack, lane: str) -> _LaneClient:
    if lane == "ws":
        client: _LaneClient = _WsKeyClient("127.0.0.1", stack.web.port)
    else:
        client = _RigctldKeyClient("127.0.0.1", stack.rigctld_port)
    await client.connect()
    return client


async def _reconnect_lane(stack: _Stack, lane: str, client: _LaneClient) -> _LaneClient:
    """Attach again: a lost radio link revokes the web control session."""
    await client.close()
    return await _connect_lane(stack, lane)


async def _key_lane(cell_id: str, client: _LaneClient) -> None:
    if isinstance(client, _WsKeyClient):
        keyed = await client.key(f"{cell_id}-key")
    else:
        keyed = await client.key()
    assert keyed, f"{cell_id}: the lane refused the key"


async def _unkey_lane(cell_id: str, client: _LaneClient) -> None:
    if isinstance(client, _WsKeyClient):
        response = await client.command(f"{cell_id}-unkey", "ptt_off")
        assert response.get("ok"), f"{cell_id}: unkey refused: {response}"
    else:
        assert await client.unkey(), f"{cell_id}: T 0 refused"


async def _refuse_new_key(cell_id: str, stack: _Stack, lane: str) -> None:
    """A new key from a fresh client is refused while the lease stands."""
    newcomer = await _connect_lane(stack, lane)
    try:
        if isinstance(newcomer, _WsKeyClient):
            refused = not await newcomer.key(f"{cell_id}-new")
        else:
            refused = not await newcomer.key()
        assert refused, f"{cell_id}: a new key was accepted on a dead link"
    finally:
        with contextlib.suppress(Exception):
            await newcomer.close()


async def _managed_doc(port: int) -> dict[str, Any]:
    status, document = await _http_json(port, "GET", "/api/v1/managed-transmit")
    assert status == 200, document
    return document


def _is_clean_receive(document: dict[str, Any]) -> bool:
    """Whether the published document claims a clean receive.

    The same combination the silent-drop row guards: intent RX, no
    owed release, observed PTT off.
    """
    managed = document["managedTransmit"]
    return (
        managed["intent"]["kind"] == "rx"
        and managed["releaseRequired"] is False
        and document["txObservation"]["observedPtt"] == "off"
    )


async def _sample_doc_while_keyed(
    cell_id: str,
    port: int,
    keyed: Callable[[], bool],
    duration_s: float,
) -> int:
    """Sample the managed-transmit document; it must never claim a clean RX.

    Returns the keyed sample count; fails when no sample was taken while
    keyed so the invariant cannot pass vacuously.
    """
    keyed_samples = 0
    end = time.monotonic() + duration_s
    while time.monotonic() < end:
        await asyncio.sleep(0.1)
        document = await _managed_doc(port)
        if keyed():
            keyed_samples += 1
            assert not _is_clean_receive(document), (
                f"{cell_id}: clean RX published while keyed: {document}"
            )
    assert keyed_samples > 0, f"{cell_id}: no keyed sample was taken"
    return keyed_samples


async def _wait_serial_ptt(
    fake: CivSerialFake, expected: bool, deadline_s: float
) -> None:
    try:
        await await_until(
            lambda: fake.ptt is expected,
            timeout=deadline_s,
            description=f"serial PTT == {expected}",
        )
    except AssertionError:
        raise AssertionError(
            f"serial PTT stayed {not expected} for {deadline_s:.1f}s"
        ) from None


def _serial_ptt_writes(fake: CivSerialFake, mark: int) -> list[bytes]:
    """PTT SET payloads the serial fake recorded since ``mark``."""
    return [
        bytes(frame.data)
        for frame in fake.commands[mark:]
        if frame.command == 0x1C and frame.sub == 0 and frame.data
    ]


class _LoseFirstKeyOff(FaultPlan):
    """Drop the first PTT-OFF datagram after the return, pass the rest."""

    dropped_first = False
    offs_seen = 0

    def is_noop(self, port: Any, direction: Any) -> bool:
        return (port, direction) != ("civ", "from_client")

    def decide(
        self, port: Any, direction: Any, packet: bytes, *, now: Any = None
    ) -> list[tuple[float, bytes]] | None:
        if (port, direction) == ("civ", "from_client") and packet.endswith(
            _PTT_OFF_END
        ):
            self.offs_seen += 1
            if not self.dropped_first:
                self.dropped_first = True
                return []
        return [(0.0, packet)]


def _cut_everything() -> FaultPlan:
    """Drop every datagram of the control and CI-V ports, both ways."""
    return FaultPlan(
        control_to_client=FaultRule(drop_probability=1.0),
        control_from_client=FaultRule(drop_probability=1.0),
        civ_to_client=FaultRule(drop_probability=1.0),
        civ_from_client=FaultRule(drop_probability=1.0),
    )


# ---------------------------------------------------------------------------
# Row 1: every port cut while keyed, the radio holds TX
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real UDP simulator, real release and retry timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_cut_while_keyed_holds_tx_then_releases_first(
    lane: str, tmp_path: Path
) -> None:
    """Row 1: all datagrams dropped both ways while keyed (hold).

    While the link is cut the simulator stays keyed, the published
    document never claims a clean receive, and a new key is refused.
    After the return the first PTT write is OFF, no PTT ON is written,
    the simulator ends in receive, and a new press afterwards works.
    """
    cell_id = f"g7250-lan-hold-{lane}"
    stack = await _stand_up_g7250_lan_stack(tmp_path, loss="hold")
    sim = stack.sim
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        logins, writes = sim.login_count, len(sim.ptt_set_writes)

        sim.fault_plan = _cut_everything()
        await await_until(
            stack.radio._session_lifecycle.recovery_in_flight,  # noqa: SLF001
            timeout=20.0,
            description="recovery to hold the session",
        )
        await _sample_doc_while_keyed(cell_id, stack.web.port, lambda: sim.ptt_on, 2.0)
        assert sim.ptt_on and len(sim.ptt_set_writes) == writes, (
            f"{cell_id}: radio left TX or was written while cut: "
            f"ptt_on={sim.ptt_on} writes={sim.ptt_set_writes[writes:]}"
        )
        await _refuse_new_key(cell_id, stack, lane)

        sim.fault_plan = None
        await _wait_ptt(sim, False, _ONE_RECOVERY_ROUND_S + _LEASE_BUDGET_S)
        await asyncio.sleep(_SETTLE_S)
        after = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert after and not any(after), (
            f"{cell_id}: PTT writes after the return: {after}"
        )
        assert not sim.ptt_on
        assert sim.login_count == logins, "the held session was logged into again"
        await _wait_released(stack.composition)
        print(f"[{cell_id}] released first on return; session held, no re-key")
        client = await _reconnect_lane(stack, lane, client)
        recheck = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert recheck and not any(recheck), (
            f"{cell_id}: PTT writes before the new press: {recheck}"
        )
        assert not sim.ptt_on, f"{cell_id}: still keyed before the new press"
        await _key_lane(f"{cell_id}-again", client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        await _unkey_lane(f"{cell_id}-again", client)
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 1b: a long cut while keyed with ptt_on_session_loss="hold"
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real UDP simulator, real release and retry timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_long_cut_still_keyed_is_released_after_return(
    lane: str, tmp_path: Path, record_property: Any
) -> None:
    """Row 1b: the cut outlasts the session hold while keyed (hold).

    The simulator drops the held session by itself (``keepalive_timeout``)
    while still keyed and with no OFF on the wire — the recorded
    real-radio shape (MOR-6505). After the return the first PTT write is
    OFF, no ON is ever written, the simulator ends in receive, the
    release debt is cleared, and a new press afterwards works.
    """
    cell_id = f"g7250-lan-long-hold-{lane}"
    stack = await _stand_up_g7250_lan_stack(
        tmp_path, loss="hold", keepalive_hold_s=_ROW3_SESSION_HOLD_S
    )
    sim = stack.sim
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        old_token = sim.token
        logins, writes = sim.login_count, len(sim.ptt_set_writes)

        sim.fault_plan = _cut_everything()
        await await_until(
            stack.radio._session_lifecycle.recovery_in_flight,  # noqa: SLF001
            timeout=20.0,
            description="recovery to hold the session",
        )
        await _sample_doc_while_keyed(cell_id, stack.web.port, lambda: sim.ptt_on, 2.0)
        # The cut stays up: the simulator drops the held session on its
        # own while still keyed. The hold expiry ends the session (and
        # retires the token) in both loss modes — only "release" unkeys
        # with it — so the reason reads "keepalive_timeout" here too.
        await await_until(
            lambda: sim.last_release_reason == "keepalive_timeout",
            timeout=_ROW3_SESSION_HOLD_S + _ONE_RECOVERY_ROUND_S,
            description="simulator to drop the held session",
        )
        assert not sim.session_held, f"{cell_id}: the session is still held"
        assert sim.token != old_token, f"{cell_id}: the token never turned"
        assert sim.ptt_on, f"{cell_id}: the radio left TX while cut"
        assert len(sim.ptt_set_writes) == writes, (
            f"{cell_id}: a wire OFF reached the radio before the return: "
            f"{sim.ptt_set_writes[writes:]}"
        )
        await _sample_doc_while_keyed(cell_id, stack.web.port, lambda: sim.ptt_on, 1.0)
        await _refuse_new_key(cell_id, stack, lane)

        sim.fault_plan = None
        returned_at = time.monotonic()
        await _wait_ptt(sim, False, _ROW3_RECOVERY_BUDGET_S + _LEASE_BUDGET_S)
        received_at = time.monotonic()
        offs = [(at, on) for at, on in sim.ptt_set_writes[writes:] if not on]
        assert offs, f"{cell_id}: no OFF reached the wire after the return"
        await asyncio.sleep(_SETTLE_S)
        after = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert after and not any(after), (
            f"{cell_id}: PTT writes after the return: {after}"
        )
        assert not sim.ptt_on
        await _wait_released(stack.composition)
        line = (
            f"G7250 long cut [{lane}]: link back -> first OFF written "
            f"{offs[0][0] - returned_at:.1f} s, "
            f"-> receive {received_at - returned_at:.1f} s, "
            f"logins {logins} -> {sim.login_count}"
        )
        print(line)
        record_property("g7250_long_cut", line)
        warnings.warn(line, UserWarning)
        client = await _reconnect_lane(stack, lane, client)
        recheck = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert recheck and not any(recheck), (
            f"{cell_id}: PTT writes before the new press: {recheck}"
        )
        assert not sim.ptt_on, f"{cell_id}: still keyed before the new press"
        await _key_lane(f"{cell_id}-again", client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        await _unkey_lane(f"{cell_id}-again", client)
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 2: the first OFF after the return is lost too
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real UDP simulator, real release and retry timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_cut_first_off_lost_is_resent_until_receive(
    lane: str, tmp_path: Path
) -> None:
    """Row 2: the first OFF after the return is lost too.

    OFF is sent again until the radio reads receive; nothing keys after
    the return and the held session is not logged into again.
    """
    cell_id = f"g7250-lan-off-lost-{lane}"
    stack = await _stand_up_g7250_lan_stack(tmp_path, loss="hold")
    sim = stack.sim
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        logins, writes = sim.login_count, len(sim.ptt_set_writes)

        sim.fault_plan = _cut_everything()
        await await_until(
            stack.radio._session_lifecycle.recovery_in_flight,  # noqa: SLF001
            timeout=20.0,
            description="recovery to hold the session",
        )
        await _sample_doc_while_keyed(cell_id, stack.web.port, lambda: sim.ptt_on, 1.0)
        assert sim.ptt_on

        plan = _LoseFirstKeyOff()
        sim.fault_plan = plan
        await _wait_ptt(sim, False, _ONE_RECOVERY_ROUND_S + _LEASE_BUDGET_S)
        assert plan.dropped_first, f"{cell_id}: no OFF was ever sent"
        assert plan.offs_seen >= 2, (
            f"{cell_id}: the lost OFF was not sent again (offs_seen={plan.offs_seen})"
        )
        await asyncio.sleep(_SETTLE_S)
        after = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert after and not any(after), (
            f"{cell_id}: PTT writes after the return: {after}"
        )
        assert not sim.ptt_on
        assert sim.login_count == logins, "the held session was logged into again"
        await _wait_released(stack.composition)
        print(f"[{cell_id}] lost OFF resent ({plan.offs_seen} seen), no re-key")
        client = await _reconnect_lane(stack, lane, client)
        recheck = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert recheck and not any(recheck), (
            f"{cell_id}: PTT writes before the new press: {recheck}"
        )
        assert not sim.ptt_on, f"{cell_id}: still keyed before the new press"
        await _key_lane(f"{cell_id}-again", client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        await _unkey_lane(f"{cell_id}-again", client)
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 3: the same cut with ptt_on_session_loss="release"
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real UDP simulator, real release and retry timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_cut_with_release_keys_nothing_after_return(
    lane: str, tmp_path: Path
) -> None:
    """Row 3: the same cut with ``ptt_on_session_loss="release"``.

    The cut stays up until the simulator drops the held session itself
    and releases its own key with no OFF on the wire; after the return
    nothing keys again: no PTT ON is written and the simulator stays in
    receive. The reclaim waits out the client's own renewal schedule:
    the token epoch turned over at the drop, but a client whose CI-V
    stream rebuilds against the owner-less simulator stays CONNECTED
    on the stale token, so only the next periodic renewal meets the
    reject and re-logs in — up to one ``TOKEN_RENEWAL_INTERVAL`` plus
    one recovery round (``_ROW3_RECOVERY_BUDGET_S``).
    """
    cell_id = f"g7250-lan-release-{lane}"
    stack = await _stand_up_g7250_lan_stack(
        tmp_path, loss="release", keepalive_hold_s=_ROW3_SESSION_HOLD_S
    )
    sim = stack.sim
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        old_token = sim.token
        writes = len(sim.ptt_set_writes)

        sim.fault_plan = _cut_everything()
        await await_until(
            stack.radio._session_lifecycle.recovery_in_flight,  # noqa: SLF001
            timeout=20.0,
            description="recovery to hold the session",
        )
        await _refuse_new_key(cell_id, stack, lane)

        # The cut stays up: the simulator drops the held session on its
        # own and releases its key with no OFF on the wire
        # (``wire_set=False`` at the session end). A wire OFF here would
        # mean Core reached a radio it should already have lost.
        await await_until(
            lambda: sim.last_release_reason == "keepalive_timeout",
            timeout=_ROW3_SESSION_HOLD_S + _ONE_RECOVERY_ROUND_S,
            description="simulator to drop the held session",
        )
        assert not sim.ptt_on, f"{cell_id}: the radio still holds TX"
        assert len(sim.ptt_set_writes) == writes, (
            f"{cell_id}: a wire OFF reached the radio before the return: "
            f"{sim.ptt_set_writes[writes:]}"
        )

        sim.fault_plan = None
        await _wait_recovered(sim, stack.radio, old_token, _ROW3_RECOVERY_BUDGET_S)
        await _wait_released(stack.composition)
        await asyncio.sleep(_SETTLE_S)
        after = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert not any(after), f"{cell_id}: the radio keyed after the return: {after}"
        assert not sim.ptt_on
        print(f"[{cell_id}] session dropped unkeyed, nothing keyed after return")
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 4: only the audio port is cut while keyed
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real UDP simulator, real audio outage timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_audio_only_cut_keeps_unkey_fast(lane: str, tmp_path: Path) -> None:
    """Row 4: only the audio port is cut while keyed.

    Control and CI-V stay alive, so the user's OFF still reaches the
    radio within 1 s — but it goes out only once the outage is really
    observable (no RX frame for a quiet window), so the row cannot pass
    on an OFF that beat the silence. The return is proven by an audio
    frame produced after the silence ended, not by queued pre-cut
    audio; no PTT ON is written after the return. (The stall of the RX
    stream itself is the silence seam's own contract, pinned by its
    simulator tests — this row pins the product behaviour: the PTT path
    does not depend on the audio port.)
    """
    cell_id = f"g7250-lan-audio-cut-{lane}"
    stack = await _stand_up_g7250_lan_stack(tmp_path, loss="hold")
    sim, radio = stack.sim, stack.radio
    client = await _connect_lane(stack, lane)
    sub = None
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        sub = await radio.audio_session.subscribe_rx(f"{cell_id}-rx")
        frames = 0

        def _drain() -> int:
            nonlocal frames
            while True:
                try:
                    packet = sub.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if packet is None:
                    break
                frames += 1
            return frames

        await await_until(
            lambda: _drain() > 0,
            timeout=5.0,
            description="RX audio frames at the client",
        )
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        writes = len(sim.ptt_set_writes)

        silence_started = time.monotonic()
        sim.audio_port_silence(at=0.0, for_seconds=_AUDIO_CUT_S)
        # The outage counts only once it is observable: no RX frame for
        # a full quiet window. An OFF sent before this point could beat
        # the silence and pass the row without any dead air.
        quiet = {"frames": _drain(), "since": time.monotonic()}

        def _outage_observable() -> bool:
            seen = _drain()
            now = time.monotonic()
            if seen != quiet["frames"]:
                quiet["frames"] = seen
                quiet["since"] = now
                return False
            return now - quiet["since"] >= _AUDIO_OUTAGE_QUIET_S

        await await_until(
            _outage_observable,
            timeout=2.0,  # the quiet window must fit inside the 3 s silence
            description="RX audio outage observable at the client",
        )
        started = time.monotonic()
        await _unkey_lane(cell_id, client)
        await _wait_ptt(sim, False, 1.0)
        off_latency = time.monotonic() - started
        offs = [(at, on) for at, on in sim.ptt_set_writes[writes:] if not on]
        assert offs, f"{cell_id}: no OFF reached the wire around the audio cut"
        assert offs[0][0] < silence_started + _AUDIO_CUT_S, (
            f"{cell_id}: the OFF missed the outage "
            f"(off at +{offs[0][0] - silence_started:.2f}s, "
            f"silence ends +{_AUDIO_CUT_S:.1f}s)"
        )
        # The return counts only on frames produced after the silence:
        # the packet's own send_seq cannot prove that (the simulator
        # exposes only the cumulative audio_rx_frames_sent while its
        # sequences keep stepping through the silence), so the floor is
        # taken after the silence is over with the queue drained empty,
        # and both counters must move past it by more than every
        # downstream buffer can hold (see _POST_SILENCE_FRAMES).
        await await_until(
            lambda: time.monotonic() >= silence_started + _AUDIO_CUT_S,
            timeout=10.0,
            description="the audio silence to end",
        )
        before = _drain()
        sent_floor = sim.audio_rx_frames_sent
        await await_until(
            lambda: (
                sim.audio_rx_frames_sent > sent_floor + _POST_SILENCE_FRAMES
                and _drain() > before + _POST_SILENCE_FRAMES
            ),
            timeout=10.0,
            description="RX audio produced after the silence ended",
        )
        after = [on for _at, on in sim.ptt_set_writes[writes:]]
        assert after and not any(after), (
            f"{cell_id}: PTT writes around the audio cut: {after}"
        )
        assert not sim.ptt_on
        print(f"[{cell_id}] unkey landed in {off_latency:.2f}s of dead audio")
    finally:
        if sub is not None:
            with contextlib.suppress(Exception):
                await sub.release()
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


class _EchoMomentWatch:
    """Catch the write-echo PTT moment as events, never timed samples.

    ``StateStore.subscribe_observations`` fires synchronously for every
    accepted observation before any broadcast throttling (the hook
    ``TxMeterLog`` uses for the same reason), so the OFF echo and the
    first real readback after the unkey cannot be missed the way a 0.1 s
    sample can. The echo lands in the shared command store in the radio
    frame task, strictly before the OFF write settles and the authority
    clears the owed release — so the document is rebuilt on every
    ``ManagedTxAuthority.subscribe_changes`` notification (also
    synchronous, and safe to read from: ``snapshot_nowait`` plus the
    store snapshot take no lock and run no ``await``) with
    ``build_managed_tx_view``, the same producer the HTTP endpoint
    serves (MOR-4279). Every rebuild while the newest PTT observation
    still comes from ``write_echo`` is kept; the first one that claims
    a clean receive is the MOR-7035 moment: the defect, pinned. A real
    readback only counts once the echo came first, so a poll reply that
    was already in flight at the unkey can never open the sampling
    gate inside the echo window.
    """

    def __init__(self, stack: _Stack) -> None:
        self._store = stack.web.command_state_store
        self._authority = stack.composition.authority
        self._tx_readback = (
            "tx_readback" in stack.web._projected_runtime_capabilities()  # noqa: SLF001
        )
        self.echo_seen = asyncio.Event()
        self.real_read_seen = asyncio.Event()
        self.defect_seen = asyncio.Event()
        self.echo_window_documents: list[dict[str, Any]] = []
        self.armed_at = 0.0
        self._unsubscribe_store = self._store.subscribe_observations(
            self._note_observation
        )
        self._unsubscribe_authority = self._authority.subscribe_changes(
            self._note_authority_change
        )

    def arm(self) -> None:
        """Only observations from now on count (drops pre-unkey polls)."""
        self.armed_at = time.monotonic()
        self.echo_seen.clear()
        self.real_read_seen.clear()
        self.defect_seen.clear()
        self.echo_window_documents.clear()

    def _rebuild_document(self) -> tuple[dict[str, Any], str | None]:
        snapshot = self._store.snapshot()
        try:
            source: str | None = snapshot.field(OBSERVED_PTT_PATH).source.source
        except KeyError:
            source = None
        return (
            build_managed_tx_view(
                self._authority.snapshot_nowait(),
                project_observed_ptt(snapshot),
                sampled_at=datetime.now(UTC),
                tx_readback_supported=self._tx_readback,
            ),
            source,
        )

    def _note_observation(self, observation: Any) -> None:
        if observation.path != OBSERVED_PTT_PATH:
            return
        if observation.timestamp_monotonic < self.armed_at:
            return
        if observation.source.source == "write_echo":
            self.echo_seen.set()
        elif self.echo_seen.is_set():
            self.real_read_seen.set()

    def _note_authority_change(self) -> None:
        if not self.echo_seen.is_set() or self.defect_seen.is_set():
            return
        document, source = self._rebuild_document()
        if source != "write_echo":
            return
        self.echo_window_documents.append(document)
        if _is_clean_receive(document):
            self.defect_seen.set()

    def close(self) -> None:
        self._unsubscribe_store()
        self._unsubscribe_authority()


# ---------------------------------------------------------------------------
# Row 5a: the document at the echo moment (MOR-7035, strict xfail)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=_PinnedDefect,
    reason="MOR-7035: the echo of our own OFF is shown as the radio's state",
)
@pytest.mark.realtime(reason="real UDP simulator, real poll and retry timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_echoed_off_momentarily_published_as_receive(
    lane: str, tmp_path: Path
) -> None:
    """Row 5a: at the echo moment the document claims a clean receive.

    Right after the unkey, while the newest PTT observation in the state
    store still comes from ``write_echo``, the page document says receive
    (``_is_clean_receive``). The assertion is the MOR-7035 defect, so it
    fails until the fix; a missing echo is a ``RuntimeError`` instead, so
    a broken harness can never count as the expected failure. Only that
    defect raises ``_PinnedDefect`` (the marker's ``raises``); every
    earlier assert fails the run.
    """
    cell_id = f"g7250-lan-echo-{lane}"
    stack = await _stand_up_g7250_lan_stack(tmp_path, loss="hold")
    sim = stack.sim
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        writes = len(sim.ptt_set_writes)

        # From here the radio echoes every de-key write but stays keyed
        # (the radio-level echo-stays-keyed shape).
        sim.ignored_civ_commands.add((0x1C, 0x00))
        watch = _EchoMomentWatch(stack)
        try:
            watch.arm()
            await _unkey_lane(cell_id, client)
            try:
                await await_until(
                    lambda: watch.defect_seen.is_set() or watch.real_read_seen.is_set(),
                    timeout=10.0,
                    description="the settled release while the echo is newest",
                )
            except AssertionError:
                if not watch.echo_seen.is_set():
                    raise RuntimeError(
                        f"{cell_id}: no write-echo PTT observation arrived"
                    ) from None
                raise RuntimeError(
                    f"{cell_id}: the release never settled after the unkey"
                ) from None
            if not watch.echo_window_documents:
                if not watch.echo_seen.is_set():
                    raise RuntimeError(
                        f"{cell_id}: no write-echo PTT observation arrived"
                    )
                raise RuntimeError(
                    f"{cell_id}: a real readback beat the release settle, "
                    "so the echo window closed before the defect could show"
                )
            clean = [
                document
                for document in watch.echo_window_documents
                if _is_clean_receive(document)
            ]
            if clean:
                raise _PinnedDefect(
                    f"{cell_id}: echo of our own OFF published as receive: {clean[0]}"
                )
            print(f"[{cell_id}] echo moment no longer published as receive")
        finally:
            watch.close()
            sim.ignored_civ_commands.discard((0x1C, 0x00))

        # The radio honours de-keys again; force_off unkeys it for real.
        status, reply = await _http_json(
            stack.web.port,
            "POST",
            "/api/v1/managed-transmit/command",
            {"operation": "force_off"},
        )
        assert status == 202, reply
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
        assert sim.ptt_set_writes[writes:][0][1] is False
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 5: the echo of our own OFF arrives but the radio stays keyed
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real UDP simulator, real poll and retry timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_echoed_off_without_unkey_never_publishes_receive(
    lane: str, tmp_path: Path
) -> None:
    """Row 5: the echoed OFF does not unkey the radio.

    The OFF write is echo-confirmed (so the write settles) but the
    radio stays keyed; Core must not publish a confirmed receive. The
    radio-level pin is ``test_civ_write_echo_lan.py``
    ``echo-stays-keyed`` (echo projects OFF, the readback corrects it
    to ON); this row covers the page document, which nothing else does.
    Sampling starts only after a real (non-echo) PTT readback arrived,
    so no sample can land on the echo of our own OFF (MOR-7035, row 5a).
    """
    cell_id = f"g7250-lan-kept-{lane}"
    stack = await _stand_up_g7250_lan_stack(tmp_path, loss="hold")
    sim = stack.sim
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        writes = len(sim.ptt_set_writes)

        # From here the radio echoes every de-key write but stays keyed
        # (the radio-level echo-stays-keyed shape).
        sim.ignored_civ_commands.add((0x1C, 0x00))
        watch = _EchoMomentWatch(stack)
        try:
            watch.arm()
            await _unkey_lane(cell_id, client)
            try:
                await await_until(
                    watch.real_read_seen.is_set,
                    timeout=10.0,
                    description="a real PTT readback after the unkey",
                )
            except AssertionError:
                raise RuntimeError(
                    f"{cell_id}: no real PTT readback arrived after the unkey"
                ) from None
            keyed_samples = 0
            on_samples = 0
            end = time.monotonic() + 12.0
            while time.monotonic() < end:
                await asyncio.sleep(0.1)
                document = await _managed_doc(stack.web.port)
                if not sim.ptt_on:
                    break
                keyed_samples += 1
                assert not _is_clean_receive(document), (
                    f"{cell_id}: confirmed receive published while keyed: {document}"
                )
                if document["txObservation"]["observedPtt"] == "on":
                    on_samples += 1
            assert keyed_samples > 0 and on_samples > 0, (
                f"{cell_id}: never observed the kept TX "
                f"(keyed={keyed_samples}, on={on_samples})"
            )
            print(f"[{cell_id}] kept TX never published as receive")
        finally:
            watch.close()
            sim.ignored_civ_commands.discard((0x1C, 0x00))

        # The radio honours de-keys again; force_off unkeys it for real.
        status, reply = await _http_json(
            stack.web.port,
            "POST",
            "/api/v1/managed-transmit/command",
            {"operation": "force_off"},
        )
        assert status == 202, reply
        await _wait_ptt(sim, False, _LEASE_BUDGET_S)
        assert sim.ptt_set_writes[writes:][0][1] is False
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 5b: the same client's second OFF after a release the radio ignored
# ---------------------------------------------------------------------------


_MOR_7023_PARKED = (
    "MOR-7023, parked 2026-12-31; comes back only if a radio is caught "
    "staying keyed after an accepted OFF"
)


@pytest.mark.xfail(strict=True, raises=_PinnedDefect, reason=_MOR_7023_PARKED)
@pytest.mark.realtime(reason="real UDP simulator, real poll and verdict timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_lan_second_off_reaches_a_radio_that_stayed_keyed(
    lane: str, tmp_path: Path
) -> None:
    """Row 5b: an echoed OFF left the radio keyed; the next OFF is written.

    The release verdict is ``still_transmitting``, so the transmission is
    still ours and the same client's next OFF must reach the radio
    (MOR-6459, adviser ruling of 2026-12-31).
    """
    cell_id = f"g7250-lan-second-off-{lane}"
    stack = await _stand_up_g7250_lan_stack(tmp_path, loss="hold")
    sim, authority = stack.sim, stack.composition.authority
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)

        sim.ignored_civ_commands.add((0x1C, 0x00))
        try:
            await _unkey_lane(cell_id, client)
            end = time.monotonic() + 10.0
            while (record := (await authority.snapshot()).last_release) is None or (
                record.verdict is not ReleaseVerdict.STILL_TRANSMITTING
            ):
                assert time.monotonic() < end, f"{cell_id}: verdict {record}"
                await asyncio.sleep(0.1)
        finally:
            sim.ignored_civ_commands.discard((0x1C, 0x00))
        assert sim.ptt_on

        try:
            await _unkey_lane(f"{cell_id}-second", client)
            await _wait_ptt(sim, False, _LEASE_BUDGET_S)
        except AssertionError as exc:
            raise _PinnedDefect(
                f"{cell_id}: the second OFF did not unkey the kept radio"
            ) from exc
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


@pytest.mark.xfail(
    strict=True,
    raises=_PinnedDefect,
    reason=_MOR_7023_PARKED,
)
@pytest.mark.realtime(reason="real UDP simulator, real time limit")
async def test_lan_time_limit_still_ends_a_key_the_radio_kept(tmp_path: Path) -> None:
    """Row 5c: nobody presses anything after an echoed OFF left the radio keyed.

    The time limit of that key keeps running until receive is read back and
    sends OFF at its original deadline (MOR-7023). The first OFF on the
    wire must land no later than that deadline plus
    ``_KEPT_KEY_DEADLINE_TOL_S`` and no earlier than that deadline minus
    the same tolerance.
    """
    cell_id = "g7250-lan-kept-tot"
    stack = await _stand_up_g7250_lan_stack(
        tmp_path, loss="hold", tot_seconds=_KEPT_KEY_TOT_S
    )
    sim, authority = stack.sim, stack.composition.authority
    client = await _connect_lane(stack, "rigctld")
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_ptt(sim, True, _KEY_DEADLINE_S)
        keyed_at = time.monotonic()
        writes = len(sim.ptt_set_writes)
        sim.ignored_civ_commands.add((0x1C, 0x00))
        try:
            await _unkey_lane(cell_id, client)
            await await_until(
                lambda: time.monotonic() > keyed_at + _KEPT_KEY_TOT_S / 2,
                timeout=_KEPT_KEY_TOT_S,
                description="half of the time limit",
            )
        finally:
            sim.ignored_civ_commands.discard((0x1C, 0x00))
        record = (await authority.snapshot()).last_release
        assert record is not None
        assert record.verdict is ReleaseVerdict.STILL_TRANSMITTING, record
        assert sim.ptt_on, f"{cell_id}: the radio left transmit before the limit"
        try:
            await _wait_ptt(sim, False, _KEPT_KEY_TOT_S / 2 + _LEASE_BUDGET_S)
        except AssertionError as exc:
            raise _PinnedDefect(
                f"{cell_id}: the time limit never unkeyed the kept radio"
            ) from exc
        offs = [(at, on) for at, on in sim.ptt_set_writes[writes:] if not on]
        assert offs, f"{cell_id}: no OFF reached the wire after the return"
        deadline = keyed_at + _KEPT_KEY_TOT_S
        assert offs[0][0] <= deadline + _KEPT_KEY_DEADLINE_TOL_S, (
            f"{cell_id}: the automatic OFF missed its deadline "
            f"(off at +{offs[0][0] - keyed_at:.2f}s, "
            f"deadline +{_KEPT_KEY_TOT_S:.1f}s "
            f"+{_KEPT_KEY_DEADLINE_TOL_S:.1f}s)"
        )
        assert offs[0][0] >= deadline - _KEPT_KEY_DEADLINE_TOL_S, (
            f"{cell_id}: the OFF predates the kept key's deadline "
            f"(off at +{offs[0][0] - keyed_at:.2f}s, "
            f"deadline +{_KEPT_KEY_TOT_S:.1f}s "
            f"-{_KEPT_KEY_DEADLINE_TOL_S:.1f}s)"
        )
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        await _tear_down_stack(stack)


# ---------------------------------------------------------------------------
# Row 6: USB serial — the device stops answering, disappears, returns
# ---------------------------------------------------------------------------


@pytest.mark.realtime(reason="real serial fake, backend reconnect timing")
@pytest.mark.parametrize("lane", ["ws", "rigctld"])
async def test_serial_vanish_while_keyed_releases_first_on_return(
    lane: str, tmp_path: Path
) -> None:
    """Row 6: the USB serial device stops answering, disappears, returns.

    Same assertions as row 1 through the serial backend: while the link
    is gone the radio holds TX, the document never claims a clean
    receive and a new key is refused; after the return the first PTT
    write is OFF, nothing keys, and a new press works afterwards.
    """
    cell_id = f"g7250-serial-{lane}"
    stack, fake, opens = await _stand_up_g7250_serial_stack(tmp_path)
    client = await _connect_lane(stack, lane)
    try:
        await _wait_ptt_observed(stack.web, _GATE_TIMEOUT_S)
        await _key_lane(cell_id, client)
        await _wait_serial_ptt(fake, True, _KEY_DEADLINE_S)
        mark = len(fake.commands)

        # The device stops answering, then disappears.
        fake.silence(10.0)
        await asyncio.sleep(1.0)
        assert fake.ptt, f"{cell_id}: silence alone unkeyed the radio"
        await _sample_doc_while_keyed(cell_id, stack.web.port, lambda: fake.ptt, 1.0)
        fake.usb_vanish()
        await await_until(
            lambda: not all(opens),
            timeout=30.0,
            description="a failed try to reopen the vanished device",
        )
        await _sample_doc_while_keyed(cell_id, stack.web.port, lambda: fake.ptt, 1.0)
        assert fake.ptt, f"{cell_id}: the radio did not hold TX while gone"
        await _refuse_new_key(cell_id, stack, lane)
        await asyncio.sleep(2.0)

        # It returns: the first PTT write is OFF and nothing keys.
        fake.usb_reappear()
        await _wait_serial_ptt(fake, False, 60.0)
        writes = _serial_ptt_writes(fake, mark)
        assert writes, f"{cell_id}: no PTT write reached the returned device"
        assert writes[0] == b"\x00", (
            f"{cell_id}: first write after the return was not OFF: {writes}"
        )
        await asyncio.sleep(_SETTLE_S)
        after = _serial_ptt_writes(fake, mark)
        assert after and all(write == b"\x00" for write in after), (
            f"{cell_id}: PTT writes after the return: {after}"
        )
        assert not fake.ptt
        await _wait_released(stack.composition)
        print(f"[{cell_id}] released first on return; no re-key")
        client = await _reconnect_lane(stack, lane, client)
        recheck = _serial_ptt_writes(fake, mark)
        assert recheck, f"{cell_id}: no PTT write before the new press"
        assert all(write == b"\x00" for write in recheck), (
            f"{cell_id}: PTT writes before the new press: {recheck}"
        )
        assert not fake.ptt, f"{cell_id}: still keyed before the new press"
        await _key_lane(f"{cell_id}-again", client)
        await _wait_serial_ptt(fake, True, _KEY_DEADLINE_S)
        await _unkey_lane(f"{cell_id}-again", client)
        await _wait_serial_ptt(fake, False, _KEY_DEADLINE_S)
    finally:
        with contextlib.suppress(Exception):
            await client.close()
        # The serial fake needs no stop of its own; its missing stop()
        # is suppressed inside the shared teardown.
        await _tear_down_stack(stack)
