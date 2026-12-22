"""External rigctld refusals through the running web server (MOR-5718)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from fake_rigctld import FakeRigctldBehavior, FakeRigctldServer
from rigplane.backends.rigctld_client import RigctldClientRadio
from rigplane.rig_loader import load_rig
from rigplane.web.server import WebConfig, WebServer
from rigplane.web.state_schema import ServerStatePublic
from testkit.test_sim_ftx1_send_cw_text import _request

_RIGS = Path(__file__).parents[1] / "rigs"
_REFUSED = {
    "rfGain": ("rf_gain", "l RF"),
    "afLevel": ("af_level", "l AF"),
    "preamp": ("preamp", "l PREAMP"),
    "att": ("att", "l ATT"),
}


@pytest.mark.asyncio
@pytest.mark.realtime(
    reason="polls a real loopback web server and a real fake-rigctld socket; "
    "the state arrives over real I/O, not a clock"
)
@pytest.mark.parametrize("profile_file", ["ft991a.toml", "ftx1.toml"])
async def test_web_survives_optional_rigctld_read_refusals(profile_file: str) -> None:
    # Exercise two shipped model profiles with the same refusal scenario; the
    # fake represents the external daemon, not a model-specific simulator.
    profile = load_rig(_RIGS / profile_file)
    behavior = FakeRigctldBehavior(
        malformed_responses={command: b"RPRT -9\n" for _, command in _REFUSED.values()}
    )
    async with FakeRigctldServer(behavior=behavior) as fake:
        radio = RigctldClientRadio(host=fake.host, port=fake.port, model=profile.model)
        await radio.connect()
        web = WebServer(
            radio,
            WebConfig(
                host="127.0.0.1", port=0, discovery=False, await_initial_state=True
            ),
        )
        try:
            # A recognized model must not replace the provider's read contract
            # with CAT fields that an external rigctld client cannot request.
            assert radio._acquisition_scheduler._profile.provider == "external_rigctld"
            await asyncio.wait_for(web.start(), timeout=20)

            async def state_when_ready(frequency: int) -> dict:
                async with asyncio.timeout(15):
                    while True:
                        status, state = await _request(web.port, "GET", "/api/v1/state")
                        assert status == 200, state
                        fields = state["fieldStatus"]
                        if (
                            state["main"]["freqHz"] == frequency
                            and state["main"]["mode"] == "USB"
                            and all(
                                fields.get(f"main.{name}", {}).get("availability")
                                == "unavailable"
                                for name in _REFUSED
                            )
                        ):
                            return state
                        await asyncio.sleep(0.05)

            state = await state_when_ready(14_074_000)
            for name in _REFUSED:
                assert state["main"][name] is None
                field_status = state["fieldStatus"][f"main.{name}"]
                assert field_status["availability"] == "unavailable"

            status, runtime = await _request(web.port, "GET", "/api/v1/runtime")
            assert status == 200, runtime
            refusals = runtime["stateAcquisition"]["scheduler"]["readRefusals"]
            for name, command in _REFUSED.values():
                refusal = refusals[f"receiver.main.operator_controls.{name}"]
                assert refusal["status"] == "unavailable"
                assert refusal["command"] == command
                assert refusal["frame"] == "RPRT -9"
                assert command in fake.commands_seen

            status, result = await _request(
                web.port,
                "POST",
                "/api/v1/commands",
                {
                    "id": "mor5718-frequency",
                    "name": "set_freq",
                    "params": {"freq": 7_074_000},
                },
            )
            assert status == 200, result
            assert result["ok"] is True, result
            assert "F 7074000" in fake.commands_seen
            await state_when_ready(7_074_000)

            # MOR-5466: a user changes the mode through the local API, which
            # queues SetMode with filter_width=None. The client must send
            # `M LSB -1` (RIG_PASSBAND_NOCHANGE keeps the 2400 Hz passband);
            # a bare `M LSB` is refused by the fake, so the POST fails and
            # the state never reaches LSB on the old code.
            status, result = await _request(
                web.port,
                "POST",
                "/api/v1/commands",
                {
                    "id": "mor5466-mode",
                    "name": "set_mode",
                    "params": {"mode": "LSB"},
                },
            )
            assert status == 200, result
            assert result["ok"] is True, result
            assert "M LSB -1" in fake.commands_seen
            # MOR-5466 follow-up: read the mode back through the public typed
            # contract instead of raw dict keys.
            async with asyncio.timeout(15):
                while True:
                    status, state = await _request(web.port, "GET", "/api/v1/state")
                    assert status == 200, state
                    parsed = ServerStatePublic.model_validate(state, strict=True)
                    if parsed.main.mode == "LSB" and parsed.main.filterWidth == 2400:
                        break
                    await asyncio.sleep(0.05)
        finally:
            await web.stop()
            await radio.disconnect()
