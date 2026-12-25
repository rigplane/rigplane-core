"""MOR-6247: the Yaesu FTX-1 preamp is read and set on the HF band group.

The FTX-1 PA command's P1 is the BAND GROUP of the tuned frequency (CAT OM
2508-C): 0 = HF/50 MHz (0 IPO, 1 AMP1, 2 AMP2), 1 = VHF and 2 = UHF (0 off,
1 on). Before the fix the profile read ``PA0;`` always while the radio was
tuned elsewhere, so at 444 MHz the program showed the HF preamp and its
buttons wrote it. The group is profile data (``[[preamp.band_groups]]``) and
one shared resolver picks it from the tuned frequency for the poll, ``get``
and ``set``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, call

import pytest

from rigplane.backends.yaesu_cat.observations import YaesuObservationAdapter
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.core.exceptions import CatReplyValidationError, CommandError
from rigplane.core.state_pipeline_contracts import (
    FieldPath,
    Observation,
    SourceMetadata,
)
from rigplane.core.state_store import StateStore
from rigplane.profiles.control_domain import preamp_band_group
from rigplane.profiles.rig_loader import RigLoadError, load_rig
from rigplane.testing.timing import await_until
from rigplane.web.server import WebConfig, WebServer
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake
from test_rig_loader import _MINIMAL_TOML, _write_toml
from test_web_server import _http_get
from test_web_split_writes import _request

_ROOT = Path(__file__).resolve().parents[1]
_FTX1_RIG = _ROOT / "rigs" / "ftx1.toml"
_FT991A_RIG = _ROOT / "rigs" / "ft991a.toml"
_FTX1_SIM = _ROOT / "rigplane_testkit" / "sim" / "profiles" / "ftx1.toml"

_PREAMP_PATH = "receiver.main.operator_controls.preamp"
_SUB_PREAMP_PATH = "receiver.sub.operator_controls.preamp"

_HF = 14_074_000
_VHF = 144_500_000
_UHF = 444_000_000  # the owner's radio: preamp ON, the program showed 0

_FTX1_BAND_GROUPS = [
    {
        "group": 0,
        "minHz": 0,
        "maxHz": 88_000_000,
        "values": [0, 1, 2],
        "labels": {"0": "IPO", "1": "AMP1", "2": "AMP2"},
    },
    {
        "group": 1,
        "minHz": 88_000_000,
        "maxHz": 400_000_000,
        "values": [0, 1],
        "labels": {"0": "OFF", "1": "ON"},
    },
    {
        "group": 2,
        "minHz": 400_000_000,
        "maxHz": 470_000_001,
        "values": [0, 1],
        "labels": {"0": "OFF", "1": "ON"},
    },
]


# ---------------------------------------------------------------------------
# Profile data
# ---------------------------------------------------------------------------


def test_ftx1_declares_the_pa_band_groups() -> None:
    profile = load_rig(_FTX1_RIG).to_profile()
    assert [
        (g.group, g.min_hz, g.max_hz, g.values, dict(g.labels or {}))
        for g in profile.pre_band_groups
    ] == [
        (0, 0, 88_000_000, (0, 1, 2), {"0": "IPO", "1": "AMP1", "2": "AMP2"}),
        (1, 88_000_000, 400_000_000, (0, 1), {"0": "OFF", "1": "ON"}),
        (2, 400_000_000, 470_000_001, (0, 1), {"0": "OFF", "1": "ON"}),
    ]
    # The radio-wide domain stays for the consumers without a frequency.
    assert profile.pre_values == (0, 1, 2)
    assert profile.pre_labels == {"0": "IPO", "1": "AMP1", "2": "AMP2"}
    # The read carries the group digit; the radio echoes it (PA1; -> PA10;).
    assert load_rig(_FTX1_RIG).commands["get_preamp"].read == "PA{band};"  # type: ignore[attr-defined]


def test_ft991a_declares_no_preamp_band_groups() -> None:
    # Its own note (rigs/ft991a.toml, PA): P1 is 0 fixed per its manual, so
    # it does not have the FTX-1's fault and keeps one PA0 form both ways.
    rig = load_rig(_FT991A_RIG)
    assert rig.pre_band_groups == ()
    assert rig.to_profile().pre_band_groups == ()
    assert rig.commands["get_preamp"].read == "PA0;"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "freq_hz,group",
    [
        (0, 0),
        (_HF, 0),
        (70_500_000, 0),  # 4 m is served by the HF/50 MHz group
        (87_999_999, 0),
        (88_000_000, 1),  # [min_hz, max_hz)
        (_VHF, 1),
        (399_999_999, 1),
        (400_000_000, 2),
        (_UHF, 2),
        (470_000_000, 2),
        (470_000_001, None),
    ],
)
def test_preamp_band_group_holds_a_half_open_range(
    freq_hz: int, group: int | None
) -> None:
    profile = load_rig(_FTX1_RIG).to_profile()
    resolved = profile.resolve_pre_band_group(freq_hz)
    assert (resolved.group if resolved is not None else None) == group


def test_preamp_band_group_is_empty_on_a_profile_without_groups() -> None:
    profile = load_rig(_FT991A_RIG).to_profile()
    assert profile.resolve_pre_band_group(_UHF) is None
    assert preamp_band_group((), _UHF) is None


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

_ONE_GROUP = """
[preamp]
values = [0, 1, 2]

[[preamp.band_groups]]
group = 0
min_hz = 0
max_hz = 30000000
values = [0, 1, 2]
labels = { "0" = "IPO", "1" = "AMP1", "2" = "AMP2" }
"""

_SECOND_GROUP = """
[[preamp.band_groups]]
group = 1
min_hz = 30000000
max_hz = 60000000
values = [0, 1]
labels = { "0" = "OFF", "1" = "ON" }
"""


def _second_group(**changes: Any) -> str:
    """``_SECOND_GROUP`` with some of its lines replaced."""
    lines = []
    for line in _SECOND_GROUP.splitlines():
        for key, value in changes.items():
            if line.startswith(f"{key} = "):
                line = f"{key} = {value}"
                break
        lines.append(line)
    return "\n".join(lines) + "\n"


def test_loader_accepts_adjacent_band_groups(tmp_path: Path) -> None:
    rig = load_rig(_write_toml(tmp_path, _MINIMAL_TOML + _ONE_GROUP + _SECOND_GROUP))
    assert [(g.group, g.min_hz, g.max_hz, g.values) for g in rig.pre_band_groups] == [
        (0, 0, 30_000_000, (0, 1, 2)),
        (1, 30_000_000, 60_000_000, (0, 1)),
    ]
    assert rig.pre_band_groups[1].labels == {"0": "OFF", "1": "ON"}
    assert rig.to_profile().pre_band_groups == rig.pre_band_groups


@pytest.mark.parametrize(
    "broken,match",
    [
        # Overlap: two groups would claim one frequency.
        (_second_group(min_hz=29_999_999), "both cover"),
        # One digit for two groups.
        (_second_group(group=0), "digits must be unique"),
        # A step the radio-wide domain does not declare.
        (
            _second_group(values=[0, 5], labels='{ "0" = "OFF", "5" = "ON" }'),
            r"are outside \[preamp\] values",
        ),
        # More than one wire digit.
        (_second_group(group=12), "integer 0-9"),
        # An empty range.
        (_second_group(max_hz=30_000_000), "min_hz < max_hz"),
        # A label table that names only some steps.
        (_second_group(labels='{ "0" = "OFF" }'), "missing entry"),
    ],
)
def test_loader_rejects_a_broken_band_group_table(
    tmp_path: Path, broken: str, match: str
) -> None:
    with pytest.raises(RigLoadError, match=match):
        load_rig(_write_toml(tmp_path, _MINIMAL_TOML + _ONE_GROUP + broken))


def test_loader_rejects_an_unknown_key_in_a_band_group(tmp_path: Path) -> None:
    with pytest.raises(RigLoadError, match="unknown key 'bands'"):
        load_rig(
            _write_toml(
                tmp_path, _MINIMAL_TOML + _ONE_GROUP + _second_group() + "bands = 2\n"
            )
        )


def test_band_groups_need_the_radio_wide_values(tmp_path: Path) -> None:
    path = _write_toml(
        tmp_path,
        _MINIMAL_TOML
        + """
[preamp]

[[preamp.band_groups]]
group = 0
min_hz = 0
max_hz = 30000000
values = [0, 1]
labels = { "0" = "OFF", "1" = "ON" }
""",
    )
    with pytest.raises(RigLoadError, match="radio-wide"):
        load_rig(path)


def test_a_profile_without_band_groups_loads_as_before(tmp_path: Path) -> None:
    rig = load_rig(_write_toml(tmp_path, _MINIMAL_TOML))
    assert rig.pre_band_groups == ()
    assert rig.pre_values is None


# ---------------------------------------------------------------------------
# Wire: the real backend on a scripted transport
# ---------------------------------------------------------------------------


def _connected_ftx1() -> YaesuCatRadio:
    radio = YaesuCatRadio("/dev/null", profile=load_rig(_FTX1_RIG))
    radio._transport._connected = True  # noqa: SLF001
    return radio


@pytest.mark.parametrize(
    "freq_hz,band,reply,value",
    [
        (_HF, 0, "PA02", 2),
        (50_125_000, 0, "PA01", 1),
        (_VHF, 1, "PA10", 0),
        (_UHF, 2, "PA21", 1),
    ],
)
async def test_get_preamp_reads_the_tuned_receivers_band_group(
    freq_hz: int, band: int, reply: str, value: int
) -> None:
    radio = _connected_ftx1()
    answers = {"FA;": f"FA{freq_hz:09d}", f"PA{band};": reply}
    radio._transport.query = AsyncMock(  # noqa: SLF001
        side_effect=lambda command: answers[command]
    )
    assert await radio.get_preamp() == value
    assert radio._transport.query.call_args_list == [  # noqa: SLF001
        call("FA;"),
        call(f"PA{band};"),
    ]


@pytest.mark.parametrize(
    "freq_hz,level,line",
    [
        (_HF, 2, "PA02;"),
        (_VHF, 1, "PA11;"),
        (_UHF, 1, "PA21;"),
        (_UHF, 0, "PA20;"),
    ],
)
async def test_set_preamp_writes_the_tuned_receivers_band_group(
    freq_hz: int, level: int, line: str
) -> None:
    radio = _connected_ftx1()
    radio._transport.query = AsyncMock(return_value=f"FA{freq_hz:09d}")  # noqa: SLF001
    radio._transport.write = AsyncMock()  # noqa: SLF001
    await radio.set_preamp(level)
    assert radio._transport.write.call_args_list == [call(line)]  # noqa: SLF001


@pytest.mark.parametrize("freq_hz", [_VHF, _UHF])
async def test_set_preamp_refuses_a_step_the_band_group_lacks(freq_hz: int) -> None:
    """AMP2 exists on HF/50 MHz only. On VHF and UHF it is refused here and
    never sent: neither to its group nor to another one."""
    radio = _connected_ftx1()
    radio._transport.query = AsyncMock(return_value=f"FA{freq_hz:09d}")  # noqa: SLF001
    radio._transport.write = AsyncMock()  # noqa: SLF001
    with pytest.raises(CommandError, match="band group"):
        await radio.set_preamp(2)
    radio._transport.write.assert_not_called()  # noqa: SLF001
    assert radio._transport.query.call_args_list == [call("FA;")]  # noqa: SLF001


async def test_preamp_refuses_a_frequency_no_band_group_covers() -> None:
    radio = _connected_ftx1()
    radio._transport.query = AsyncMock(return_value="FA999000000")  # noqa: SLF001
    radio._transport.write = AsyncMock()  # noqa: SLF001
    with pytest.raises(CommandError, match="No preamp band group"):
        await radio.set_preamp(1)
    with pytest.raises(CommandError, match="No preamp band group"):
        await radio.get_preamp()
    radio._transport.write.assert_not_called()  # noqa: SLF001
    # Only the two frequency reads went out: no PA line.
    assert radio._transport.query.call_args_list == [  # noqa: SLF001
        call("FA;"),
        call("FA;"),
    ]


async def test_get_preamp_rejects_an_answer_from_another_band_group() -> None:
    radio = _connected_ftx1()
    answers = {"FA;": f"FA{_UHF:09d}", "PA2;": "PA11"}
    radio._transport.query = AsyncMock(  # noqa: SLF001
        side_effect=lambda command: answers[command]
    )
    with pytest.raises(CatReplyValidationError, match="band group mismatch"):
        await radio.get_preamp()


async def test_the_tuned_receiver_picks_the_group() -> None:
    """``receiver`` names the receiver whose frequency decides: SUB's own
    frequency (``FB;``) puts the write on SUB's band group."""
    radio = _connected_ftx1()
    answers = {"FB;": f"FB{_UHF:09d}"}
    radio._transport.query = AsyncMock(  # noqa: SLF001
        side_effect=lambda command: answers[command]
    )
    radio._transport.write = AsyncMock()  # noqa: SLF001
    await radio.set_preamp(1, receiver=1)
    assert radio._transport.write.call_args_list == [call("PA21;")]  # noqa: SLF001


@pytest.mark.parametrize("operation", ["get", "set"])
async def test_a_retune_waits_for_the_preamp_exchange(operation: str) -> None:
    """MOR-6284: a second client retunes MAIN from 20 m to 70 cm while the
    preamp request sits between ``FA`` and ``PA``. The retune goes out after
    the ``PA`` line, so the step lands on the group it was meant for."""
    radio = _connected_ftx1()
    wire: list[str] = []
    retunes: list[asyncio.Task[None]] = []

    async def query(command: str, *args: Any, **kwargs: Any) -> str:
        wire.append(command)
        if command == "FA;":
            retunes.append(asyncio.create_task(radio.set_freq(_UHF)))
            # Let the other client run as far as it can.
            for _ in range(5):
                await asyncio.sleep(0)
            return f"FA{_HF:09d}"
        return "PA02"

    async def write(command: str, *args: Any, **kwargs: Any) -> None:
        wire.append(command)

    radio._transport.query = AsyncMock(side_effect=query)  # noqa: SLF001
    radio._transport.write = AsyncMock(side_effect=write)  # noqa: SLF001
    if operation == "get":
        assert await radio.get_preamp() == 2
    else:
        await radio.set_preamp(1)
    await asyncio.gather(*retunes)
    assert wire == [
        "FA;",
        "PA0;" if operation == "get" else "PA01;",
        f"FA{_UHF:09d};",
    ]


@pytest.mark.parametrize(
    ("stored", "tuned", "reads"),
    [
        (_HF, _UHF, ["PA2;"]),
        (_HF, 7_074_000, []),  # same group: the slow lane is enough
        (None, _UHF, []),  # first reading: nothing old to replace
    ],
)
async def test_a_band_group_change_publishes_the_new_groups_preamp_with_it(
    stored: int | None, tuned: int, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOR-6284: the frequency that switches the step labels and the preamp
    they describe arrive in one batch."""
    radio, fake, wire = _radio_on_sim(monkeypatch)
    assert fake.model.handle("PA21;") is None
    fake.frequency_hz = tuned
    store = StateStore()
    if stored is not None:
        store.apply(
            Observation(
                path=FieldPath.active("main", "freq_mode", "freq_hz"),
                value=stored,
                source=SourceMetadata(source="poll_response", provider="test"),
                timestamp_monotonic=1.0,
            )
        )
    radio._state_store = store
    await radio._transport.connect()
    try:
        wire.clear()
        batch = await YaesuObservationAdapter.from_radio(radio).poll_medium()
    finally:
        await radio._transport.close()
    assert [line for line in wire if line.startswith("PA")] == reads
    values = {str(item.path): item.value for item in batch}
    assert values["receiver.main.active.freq_mode.freq_hz"] == tuned
    assert values.get(_PREAMP_PATH) == (1 if reads else None)


# ---------------------------------------------------------------------------
# The real backend on the CAT simulator: a band switch changes the report
# ---------------------------------------------------------------------------


def _radio_on_sim(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[YaesuCatRadio, YaesuCatSerialFake, list[str]]:
    """The real FTX-1 backend on the CAT simulator, with a wire log.

    Every wire line reaches the simulator, so the production template,
    parser and transport run. The caller owns connect/close.
    """
    radio = YaesuCatRadio("/dev/fixture", profile=load_rig(_FTX1_RIG))
    fake = YaesuCatSerialFake.from_profile(_ROOT, _FTX1_SIM, rig_path=_FTX1_RIG)
    wire: list[str] = []
    handle = fake.model.handle_with_outcome

    def logged(line: str) -> Any:
        wire.append(line)
        return handle(line)

    monkeypatch.setattr(fake.model, "handle_with_outcome", logged)

    async def open_port(*args: Any, **kwargs: Any) -> Any:
        return await fake.open_serial_connection()

    monkeypatch.setattr(
        "rigplane.backends.yaesu_cat.transport.open_serial_port", open_port
    )
    return radio, fake, wire


def _preamp_of(observations: tuple[Any, ...]) -> Any:
    return {str(item.path): item.value for item in observations}[_PREAMP_PATH]


async def test_poll_reports_the_preamp_of_the_tuned_band_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's radio at 444 MHz: HF IPO, VHF off, UHF on (MOR-6247:
    ``PA0;``->``PA00;``, ``PA1;``->``PA10;``, ``PA2;``->``PA21;``). The slow
    lane asks the group of the tuned frequency, so the published value is
    the UHF one, and it follows a band change. SUB's own read (MOR-6307)
    asks the group of SUB's frequency, HF in this profile."""
    radio, fake, wire = _radio_on_sim(monkeypatch)
    assert fake.model.handle("PA21;") is None
    wire.clear()
    await radio._transport.connect()
    try:
        adapter = YaesuObservationAdapter.from_radio(radio)
        fake.frequency_hz = _UHF
        assert _preamp_of(await adapter.poll_slow_controls()) == 1
        fake.frequency_hz = _HF
        assert await radio.read_preamp(0) == 0
        fake.frequency_hz = _VHF
        assert await radio.read_preamp(0) == 0
    finally:
        await radio._transport.close()
    assert [line for line in wire if line.startswith("PA")] == [
        "PA2;",
        "PA0;",
        "PA0;",
        "PA1;",
    ]


# ---------------------------------------------------------------------------
# Web: the band-group table reaches the UI beside the radio-wide domain
# ---------------------------------------------------------------------------


class _Writer:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None


def _json_response(writer: _Writer) -> tuple[int, dict]:
    text = writer.buffer.decode("ascii", errors="replace")
    status = int(text.split(" ", 2)[1])
    body_start = text.index("\r\n\r\n") + 4
    return status, json.loads(text[body_start:] or "{}")


def _web(model: str) -> WebServer:
    srv = WebServer(None, WebConfig(host="127.0.0.1", port=0, radio_model=model))
    srv._server = type(  # noqa: SLF001
        "_Server",
        (),
        {
            "sockets": [
                type("_Socket", (), {"getsockname": lambda self: ("127.0.0.1", 0)})()
            ]
        },
    )()
    return srv


async def _get(srv: WebServer, path: str) -> dict:
    writer = _Writer()
    await srv._handle_http(writer, "GET", path, headers={})  # noqa: SLF001
    status, payload = _json_response(writer)
    assert status == 200
    return payload


@pytest.mark.parametrize(
    "model,expected",
    [("FTX-1", _FTX1_BAND_GROUPS), ("FT-991A", None), ("IC-7300", None)],
)
async def test_capability_endpoints_publish_the_preamp_band_groups(
    model: str, expected: list[dict[str, object]] | None
) -> None:
    """Both endpoints that carry ``preValues``/``preLabels`` also carry the
    band groups the UI selects from by the tuned frequency (MOR-6247); a
    radio without groups publishes no ``preBandGroups`` key at all."""
    srv = _web(model)
    capabilities = await _get(srv, "/api/v1/capabilities")
    assert capabilities.get("preBandGroups") == expected
    info = await _get(srv, "/api/v1/info")
    assert info["capabilities"].get("preBandGroups") == expected


async def test_the_radio_wide_preamp_domain_is_still_published() -> None:
    capabilities = await _get(_web("FTX-1"), "/api/v1/capabilities")
    assert capabilities["preValues"] == [0, 1, 2]
    assert capabilities["preLabels"] == {"0": "IPO", "1": "AMP1", "2": "AMP2"}


def _published(web: WebServer, path: str) -> Any:
    """The observed value of *path*, ``None`` before its first observation."""
    try:
        return web.command_state_store.snapshot().field(path).value
    except KeyError:
        return None


async def test_http_preamp_tracks_tuned_band_and_preserves_hf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, fake, wire = _radio_on_sim(monkeypatch)
    assert fake.model.handle("PA02;") is None
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    try:
        await radio.connect()
        await web.start()
        status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/capabilities")
        assert status == 200
        assert json.loads(body)["preBandGroups"] == _FTX1_BAND_GROUPS

        # The band is changed on the radio itself: the sim profile is seeded
        # in MEMORY mode, where the radio refuses every MAIN ``FA`` SET.
        for frequency, preamp in ((_HF, 2), (_UHF, 0)):
            fake.frequency_hz = frequency
            await await_until(
                lambda: (
                    _published(web, "receiver.main.active.freq_mode.freq_hz")
                    == frequency
                    and _published(web, _PREAMP_PATH) == preamp
                ),
                timeout=20,
            )
            status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/state")
            assert status == 200
            state = json.loads(body)
            assert state["main"]["freqHz"] == frequency
            assert state["main"]["preamp"] == preamp

        status, result = await _request(web, "http", "set_preamp", {"level": 1})
        assert status == 200 and result["ok"] is True
        await await_until(lambda: "PA21;" in wire, timeout=20)
        await await_until(lambda: _published(web, _PREAMP_PATH) == 1, timeout=20)
        status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/state")
        assert status == 200 and json.loads(body)["main"]["preamp"] == 1
        assert fake.model.handle("PA0;") == "PA02;"
        assert "PA01;" not in wire and "PA00;" not in wire
    finally:
        await web.stop()
        await radio.disconnect()


async def test_http_sub_preamp_is_the_group_of_subs_frequency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOR-6307: MAIN on HF, SUB on 70 cm. The web state carries each
    receiver's own preamp, and ``set_preamp`` with ``receiver: 1`` writes
    SUB's band group and leaves MAIN's alone."""
    radio, fake, wire = _radio_on_sim(monkeypatch)
    assert fake.model.handle("PA02;") is None
    fake.frequency_hz = _HF
    assert fake.model.handle(f"FB{_UHF:09d};") is None
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    try:
        await radio.connect()
        await web.start()
        await await_until(
            lambda: (
                _published(web, _PREAMP_PATH) == 2
                and _published(web, _SUB_PREAMP_PATH) == 0
            ),
            timeout=20,
        )
        status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/capabilities")
        assert status == 200 and "preamp_sub" in json.loads(body)["capabilities"]

        wire.clear()
        status, result = await _request(
            web, "http", "set_preamp", {"level": 1, "receiver": 1}
        )
        assert status == 200 and result["ok"] is True
        await await_until(lambda: _published(web, _SUB_PREAMP_PATH) == 1, timeout=20)
        status, _, body = await _http_get("127.0.0.1", web.port, "/api/v1/state")
        state = json.loads(body)
        assert state["sub"]["preamp"] == 1
        assert state["main"]["preamp"] == 2
        writes = [line for line in wire if line.startswith("PA") and len(line) == 5]
        assert writes == ["PA21;"]
    finally:
        await web.stop()
        await radio.disconnect()


async def test_http_preamp_does_not_write_when_frequency_query_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    radio, fake, wire = _radio_on_sim(monkeypatch)
    web = WebServer(radio, WebConfig(host="127.0.0.1", port=0, discovery=False))
    try:
        await radio.connect()
        await web.start()
        await await_until(lambda: "FA;" in wire, timeout=20)
        handle = fake.model.handle_with_outcome

        def silent_fa(line: str) -> Any:
            reply, outcome = handle(line)
            return (None, outcome) if line == "FA;" else (reply, outcome)

        monkeypatch.setattr(fake.model, "handle_with_outcome", silent_fa)
        wire.clear()
        status, result = await _request(web, "http", "set_preamp", {"level": 1})
        assert status == 500 and result["error"] == "command_failed"
        assert "FA;" in wire
        assert not any(line.startswith("PA") and len(line) == 5 for line in wire)
    finally:
        await web.stop()
        await radio.disconnect()
