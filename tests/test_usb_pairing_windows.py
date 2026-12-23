"""Replay Windows USB topologies without opening hardware devices."""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rigplane.audio._usb_adapt_windows import adapt_windows
from rigplane.audio._usb_pairing import PairOk, PairRefused, pair
from rigplane.audio.backend import AudioDeviceConfig
from rigplane.core.usb_identity import UsbAudioIdentity, UsbFunctionId
from rigplane.profiles import get_radio_profile
from rigplane.testing.timing import await_until, virtual_clock, wait_until


def _w1_session():
    return json.loads(
        Path("tests/fixtures/usb_audio/windows/w1-gtr7-ic7300.json").read_text()
    )["sessions"][0]


def _synthetic_session(*, nested=False, codec=("08BB", "2901")):
    from rigplane.audio._windows_devnode import DevNodeRecord
    from rigplane.audio._usb_raw_windows import RawWindows

    hub = r"USB\VID_1234&PID_0001\H"
    child_hub = r"USB\VID_1234&PID_0002\N"
    serial = r"USB\VID_10C4&PID_EA60\S"
    audio = rf"USB\VID_{codec[0]}&PID_{codec[1]}\C"
    rows = [
        DevNodeRecord("ROOT", "", "System", "", "", (), ()),
        DevNodeRecord(hub, "ROOT", "USB", "Hub", "", (), (r"USB\USB20_HUB",)),
        DevNodeRecord(serial, hub, "Ports", "Serial (COM3)", "", (), ()),
        DevNodeRecord(
            audio, child_hub if nested else hub, "MEDIA", "Codec", "", (), ()
        ),
        DevNodeRecord(
            r"SWD\MMDEVAPI\{0.0.1.capture}",
            audio,
            "AudioEndpoint",
            "Microphone (USB Audio CODEC )",
            "",
            (),
            (),
        ),
        DevNodeRecord(
            r"SWD\MMDEVAPI\{0.0.0.render}",
            audio,
            "AudioEndpoint",
            "Speakers (USB Audio CODEC )",
            "",
            (),
            (),
        ),
    ]
    if nested:
        rows.append(
            DevNodeRecord(
                child_hub, hub, "USB", "Nested hub", "", (), (r"USB\USB20_HUB",)
            )
        )
    from test_usb_pairing_rules import _snapshot

    enumeration = _snapshot().portaudio
    # PortAudio list positions are its indices, including non-audio entries.
    devices = [
        dict(
            asdict(enumeration.devices[0]),
            index=i,
            name="Built-in",
            max_input_channels=0,
            max_output_channels=0,
        )
        for i in range(6)
    ]
    for device in enumeration.devices:
        devices[device.index] = asdict(device)
    return {
        "raw": {
            "windows": RawWindows("cfgmgr32", tuple(rows)).to_json_dict(),
            "serial_ports": [],
            "portaudio": {**enumeration.to_json_dict(), "devices": devices},
        }
    }


def _w3_session():
    return json.loads(
        Path("tests/fixtures/usb_audio/windows/w3-ic7610-dual-cp210x.json").read_text()
    )["sessions"][0]


# Endpoint renames on the dual-codec W3 shape. The Windows "2-" duplicate
# disambiguation prefix moves onto the IC-7610 endpoints (the IC-7300 keeps
# the plain names), and the user renames the IC-7610 endpoints to Finnish.
# Pairing must keep following hub topology, never the endpoint names.
W3_ENDPOINT_RENAMES = {
    "recorded": {},
    "duplicate-prefix-on-ic7610": {
        "Microphone (USB Audio CODEC )": "Microphone (2- USB Audio CODEC )",
        "Speakers (USB Audio CODEC )": "Speakers (2- USB Audio CODEC )",
        "Microphone (2- USB Audio CODEC )": "Microphone (USB Audio CODEC )",
        "Speakers (2- USB Audio CODEC )": "Speakers (USB Audio CODEC )",
    },
    "renamed-ic7610-finnish": {
        "Microphone (USB Audio CODEC )": "Mikrofoni (USB Audio CODEC)",
        "Speakers (USB Audio CODEC )": "Kaiuttimet (USB Audio CODEC)",
    },
}


def rename_w3_endpoints(session, renames):
    """Rename endpoint names on the devnode and PortAudio sides as one."""
    for row in session["raw"]["windows"]["devnodes"]:
        if row["class_name"] == "AudioEndpoint":
            row["friendly_name"] = renames.get(
                row["friendly_name"], row["friendly_name"]
            )
    for device in session["raw"]["portaudio"]["devices"]:
        device["name"] = renames.get(device["name"], device["name"])
    return session


@pytest.mark.parametrize("variant", W3_ENDPOINT_RENAMES)
def test_w3_dual_cp210x_pair_each_radio_by_topology(variant):
    session = rename_w3_endpoints(_w3_session(), W3_ENDPOINT_RENAMES[variant])
    paired_7610 = pair(
        adapt_windows(session), "COM5", get_radio_profile("IC-7610").usb_identity
    )
    assert isinstance(paired_7610, PairOk), paired_7610
    assert (paired_7610.rx_index, paired_7610.tx_index) == (1, 5)
    assert paired_7610.codec_node == r"USB\VID_08BB&PID_2901\R4S3UJHC5ES"
    standby_7610 = pair(
        adapt_windows(session), "COM6", get_radio_profile("IC-7610").usb_identity
    )
    assert isinstance(standby_7610, PairOk), standby_7610
    assert standby_7610.codec_node == paired_7610.codec_node
    paired_7300 = pair(
        adapt_windows(session), "COM3", get_radio_profile("IC-7300").usb_identity
    )
    assert isinstance(paired_7300, PairOk), paired_7300
    assert (paired_7300.rx_index, paired_7300.tx_index) == (2, 6)
    assert paired_7300.codec_node == r"USB\VID_08BB&PID_2901\R7PXJWSI2XG"


def _inject_windows(monkeypatch, session):
    from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
    from rigplane.audio._usb_raw_windows import RawWindows

    enumeration = session["raw"]["portaudio"]
    sd = SimpleNamespace(
        query_devices=lambda: enumeration["devices"],
        query_hostapis=lambda: [
            {
                "name": api["name"],
                "devices": [
                    d["index"]
                    for d in enumeration["devices"]
                    if d["hostapi"] == api["index"]
                ],
                "default_input_device": api["default_input"],
                "default_output_device": api["default_output"],
            }
            for api in enumeration["hostapis"]
        ],
    )
    backend = FakeAudioBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(d["index"]),
                name=d["name"],
                input_channels=d["max_input_channels"],
                output_channels=d["max_output_channels"],
            )
            for d in enumeration["devices"]
        ]
    )
    monkeypatch.setattr("rigplane.audio.usb_driver.platform.system", lambda: "Windows")
    monkeypatch.setattr("rigplane.audio.usb_driver._get_uid_map", lambda: {})
    monkeypatch.setattr(
        "rigplane.audio.usb_driver._extract_sounddevice_module", lambda _backend: sd
    )
    monkeypatch.setattr(
        "rigplane.audio._usb_raw_windows.read_raw_windows",
        lambda timeout_s: RawWindows.from_json_dict(session["raw"]["windows"]),
    )
    return backend, sd


@pytest.fixture
def snapshot():
    return adapt_windows(_w1_session())


@pytest.mark.parametrize(
    "identity", [None, UsbAudioIdentity(frozenset({UsbFunctionId("08BB", "2901")}))]
)
def test_s2_s5_w1_mme_pair_with_or_without_profile(snapshot, identity):
    result = pair(snapshot, "com3", identity)
    assert isinstance(result, PairOk)
    assert (result.rx_index, result.tx_index, result.hostapi) == (1, 5, "MME")
    assert result.codec_node.startswith("USB\\VID_08BB&PID_2901\\")
    assert result.rx_id.startswith("SWD\\MMDEVAPI\\{0.0.1.")
    assert result.tx_id.startswith("SWD\\MMDEVAPI\\{0.0.0.")
    assert result.evidence


def test_mor5389_healthy_cfgmgr32_capture_pairs_ic7300():
    bundle = json.loads(
        Path("tests/fixtures/usb_audio/windows/mor5389-healthy-ic7300.json").read_text()
    )
    session = bundle["sessions"][0]
    radio = session["radios"][0]
    result = pair(
        adapt_windows(session),
        radio["serial_port"],
        get_radio_profile(radio["profile"]).usb_identity,
    )
    assert isinstance(result, PairOk), result
    assert (result.rx_index, result.tx_index, result.hostapi) == (
        0,
        1,
        "Windows WASAPI",
    )
    assert result.codec_node == r"USB\VID_08BB&PID_2901\RAAAAAAAAAK"


def test_s2_w1_wrong_codec_identity_retains_nearby_mme_candidates(snapshot):
    result = pair(
        snapshot, "COM3", UsbAudioIdentity(frozenset({UsbFunctionId("0D8C", "0016")}))
    )
    assert isinstance(result, PairRefused)
    assert (result.reason, result.wire_reason) == (
        "codec_identity_mismatch",
        "usb_topology_unavailable",
    )
    assert {
        (candidate.portaudio_index, candidate.direction)
        for candidate in result.candidates
        if candidate.near_radio
    } == {(1, "capture"), (5, "render")}
    assert all(candidate.hostapi == "MME" for candidate in result.candidates)
    assert result.candidates[0].near_radio


@pytest.mark.parametrize("hri_has_com_name", [True, False])
@pytest.mark.parametrize(
    "condition",
    [
        "pair",
        "undeclared",
        "second-radio",
        "duplicate-cat",
        "duplicate-hri",
        "no-profile",
        "codec-only",
        "empty-functions",
    ],
)
def test_declared_serial_functions_share_one_radio_hub(condition, hri_has_com_name):
    from dataclasses import replace

    session = _synthetic_session(codec=("0D8C", "0016"))
    rows = session["raw"]["windows"]["devnodes"]
    serial = rows[2]
    serial["instance_id"] = r"USB\VID_10C4&PID_EA70\S"
    serial["class_name"] = "USB"
    serial["friendly_name"] = "Dual UART"
    for interface, port in (("00", "COM3"), ("01", "COM4")):
        rows.append(
            {
                **serial,
                "instance_id": rf"USB\VID_10C4&PID_EA70&MI_{interface}\S",
                "parent_id": serial["instance_id"],
                "class_name": "Ports",
                "friendly_name": f"UART ({port})",
            }
        )
    hri = {
        **serial,
        "instance_id": r"USB\VID_26AA&PID_0030\HRI",
        "class_name": "Ports",
        "friendly_name": "HRI (COM5)" if hri_has_com_name else "HRI",
    }
    rows.append(hri)
    identity = get_radio_profile("FTX-1").usb_identity
    extras = {
        "undeclared": (("FFFF", "0001"),),
        "second-radio": (("10C4", "EA70"), ("26AA", "0030")),
        "duplicate-cat": (("10C4", "EA70"),),
        "duplicate-hri": (("26AA", "0030"),),
    }.get(condition, ())
    for index, (vid, pid) in enumerate(extras):
        rows.append(
            {
                **hri,
                "instance_id": rf"USB\VID_{vid}&PID_{pid}\extra{index}",
                "friendly_name": f"Extra (COM{index + 6})",
            }
        )
    if condition == "no-profile":
        identity = None
    elif condition == "codec-only":
        identity = UsbAudioIdentity(identity.audio_codec)
    elif condition == "empty-functions":
        identity = replace(identity, serial_functions=())
    snapshot = adapt_windows(session)
    result = pair(snapshot, "COM3", identity)
    if condition in {"pair", "no-profile"}:
        assert isinstance(result, PairOk), result
        assert (result.rx_index, result.tx_index, result.hostapi) == (1, 5, "MME")
        assert result.codec_node == r"USB\VID_0D8C&PID_0016\C"
    else:
        assert isinstance(result, PairRefused), result
        assert (result.reason, result.wire_reason) == (
            "serial_ambiguous",
            "usb_ambiguous",
        )
        assert {
            (candidate.portaudio_index, candidate.direction)
            for candidate in result.candidates
            if candidate.near_radio
        } == {(1, "capture"), (5, "render")}


@pytest.mark.parametrize("direction", ["rx", "tx"])
@pytest.mark.parametrize(
    "name_fallback,trailing_space",
    [(False, False), (True, False), (True, True)],
    ids=["endpoint-id", "name-id", "trailing-space-name-id"],
)
async def test_stable_override_revalidated_on_every_open(
    monkeypatch, direction, name_fallback, trailing_space
):
    from rigplane.audio import _usb_pairing
    from rigplane.audio.usb_driver import (
        AudioDeviceSelectionError,
        UsbAudioDriver,
    )

    session = _w1_session()
    if trailing_space:
        listed_name = "USB Audio CODEC 12345678901234 "
        assert len(listed_name) == 31
        for row in session["raw"]["windows"]["devnodes"]:
            if row["class_name"] == "AudioEndpoint":
                row["friendly_name"] = listed_name + "endpoint"
        for index in (1, 5):
            session["raw"]["portaudio"]["devices"][index]["name"] = listed_name
    if name_fallback:
        rows = session["raw"]["windows"]["devnodes"]
        for row in tuple(rows):
            if row["class_name"] == "AudioEndpoint":
                rows.append(dict(row, instance_id=row["instance_id"] + "-duplicate"))
    refusal = pair(adapt_windows(session), "missing", None)
    assert isinstance(refusal, PairRefused)
    choices = {
        c.direction: c.stable_id
        for c in refusal.candidates
        if c.portaudio_index in {1, 5}
    }
    if trailing_space:
        assert choices == {
            "capture": "MME|name:USB Audio CODEC 12345678901234 ",
            "render": "MME|name:USB Audio CODEC 12345678901234 ",
        }
    elif name_fallback:
        assert choices["capture"] == "MME|name:Microphone (USB Audio CODEC )"
        assert choices["render"] == "MME|name:Speakers (USB Audio CODEC )"
    backend, _ = _inject_windows(monkeypatch, session)
    pairing = Mock(side_effect=AssertionError("explicit choices must bypass pairing"))
    monkeypatch.setattr(_usb_pairing, "pair", pairing)
    driver = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        rx_device=choices["capture"],
        tx_device=choices["render"],
    )
    start = (
        (lambda: driver.start_rx(lambda _frame: None))
        if direction == "rx"
        else driver.start_tx
    )
    stop = driver.stop_rx if direction == "rx" else driver.stop_tx
    try:
        await start()
        assert (driver.selected_rx_device.index, driver.selected_tx_device.index) == (
            1,
            5,
        )
        await stop()
        # Keep the same driver, but remove the saved endpoint from the next enumeration.
        index = 1 if direction == "rx" else 5
        devices = [d for d in backend.list_devices() if int(d.id) != index]
        monkeypatch.setattr(backend, "list_devices", lambda: devices)
        session["raw"]["portaudio"]["devices"][index]["name"] = "Removed device"
        with pytest.raises(
            AudioDeviceSelectionError,
            match=f"Unknown {direction.upper()} device override",
        ):
            await start()
        assert (
            len(backend.rx_streams)
            + len(backend.tx_streams)
            + len(backend.duplex_streams)
            == 1
        )
        pairing.assert_not_called()
    finally:
        await stop()


@pytest.mark.parametrize(
    "direction,index,flow", [("rx", 1, "capture"), ("tx", 5, "render")]
)
@pytest.mark.parametrize("condition", ["missing", "ambiguous", "empty"])
async def test_stable_override_refuses_without_pairing_or_streams(
    monkeypatch, direction, index, flow, condition
):
    from rigplane.audio import _usb_pairing
    from rigplane.audio.usb_driver import (
        AudioDeviceAmbiguousError,
        AudioDeviceSelectionError,
        UsbAudioDriver,
    )

    session = _w1_session()
    refusal = pair(adapt_windows(session), "missing", None)
    assert isinstance(refusal, PairRefused)
    selector = next(
        c.stable_id
        for c in refusal.candidates
        if c.portaudio_index == index and c.direction == flow
    )
    if condition == "ambiguous":
        devices = session["raw"]["portaudio"]["devices"]
        devices[2] = dict(devices[index], index=2)
    else:
        selector = "MME|name:missing saved device"
        # A stale id must not fall through to the legacy substring matcher.
        session["raw"]["portaudio"]["devices"][index]["name"] = (
            selector + " replacement"
        )
    backend, _ = _inject_windows(monkeypatch, session)
    if condition == "empty":
        monkeypatch.setattr(backend, "list_devices", lambda: [])
    pairing = Mock(side_effect=AssertionError("explicit choices must bypass pairing"))
    monkeypatch.setattr(_usb_pairing, "pair", pairing)
    driver = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        **{direction + "_device": selector},
    )
    error = (
        AudioDeviceAmbiguousError
        if condition == "ambiguous"
        else AudioDeviceSelectionError
    )
    message = "Ambiguous" if condition == "ambiguous" else "Unknown"
    with pytest.raises(error, match=f"{message} {direction.upper()} device override"):
        if direction == "rx":
            await driver.start_rx(lambda _frame: None)
        else:
            await driver.start_tx()
    assert not (backend.rx_streams or backend.tx_streams or backend.duplex_streams)
    pairing.assert_not_called()


@pytest.mark.parametrize(
    "session",
    [_w1_session, lambda: _synthetic_session(nested=True)],
    ids=["w1-ic7300", "nested-ic7610"],
)
@pytest.mark.parametrize("serial_name", [None, "Radio COM3"])
async def test_driver_shared_pairing_selects_mme_indices(
    monkeypatch, session, serial_name
):
    from rigplane.audio import _usb_pairing
    from rigplane.audio.usb_driver import UsbAudioDriver

    session = session()
    if serial_name is not None:
        next(
            row
            for row in session["raw"]["windows"]["devnodes"]
            if row["class_name"] == "Ports"
        )["friendly_name"] = serial_name
    session["raw"]["serial_ports"] = []
    backend, _ = _inject_windows(monkeypatch, session)
    paired = []
    shared_pair = _usb_pairing.pair

    def record_pair(snapshot, port, identity):
        result = shared_pair(snapshot, port, identity)
        paired.append(result)
        return result

    monkeypatch.setattr(_usb_pairing, "pair", record_pair)
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    await driver.start_rx(lambda _frame: None)
    try:
        assert (driver.selected_rx_device.index, driver.selected_tx_device.index) == (
            1,
            5,
        )
        assert driver.rx_running
        assert len(paired) == 1
        assert isinstance(paired[0], PairOk)
        assert paired[0].hostapi == "MME"
    finally:
        await driver.stop_rx()


async def test_driver_refusal_carries_candidates_and_profile_identity(monkeypatch):
    from rigplane.audio.usb_driver import UsbAudioDriver, audio_start_failure_reason

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    driver = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        usb_identity=UsbAudioIdentity(frozenset({UsbFunctionId("0D8C", "0016")})),
    )
    with pytest.raises(RuntimeError) as raised:
        await driver.start_rx(lambda _frame: None)
    error = raised.value
    assert error.reason == "codec_identity_mismatch"
    assert error.evidence[-1] == "refused:codec_identity_mismatch"
    assert {
        (c.portaudio_index, c.direction) for c in error.candidates if c.near_radio
    } == {(1, "capture"), (5, "render")}
    assert all(
        c.stable_id and c.display_name and c.hostapi == "MME" for c in error.candidates
    )
    assert audio_start_failure_reason(error) == "usb_topology_unavailable"
    assert not backend.rx_streams


@pytest.mark.parametrize(
    "cause", ["native_pending", "powershell_fallback", "pool_saturated"]
)
async def test_tree_overrun_cause_and_duration(monkeypatch, virtual_clock, cause):
    import subprocess

    from rigplane.audio import _usb_raw_windows, usb_driver

    backend, _ = _inject_windows(monkeypatch, _w3_session())

    wait = usb_driver._UsbTreeRead.wait

    async def waited(read, timeout):
        virtual_clock.advance(0.125)
        if cause == "native_pending":
            raise usb_driver.AudioCaptureOpenTimeoutError("pending")
        return await wait(read, timeout)

    def submit(_fn, *, reserve_workers):
        if not reserve_workers:
            virtual_clock.advance(0.125)
        raise usb_driver.AudioWorkerPoolSaturatedError("full")

    def fallback(_timeout):
        notify = _usb_raw_windows._fallback_started.get()
        assert notify is not None
        if cause == "powershell_fallback":
            notify()
        raise subprocess.TimeoutExpired("topology", 5)

    monkeypatch.setattr(usb_driver._UsbTreeRead, "wait", waited)
    if cause == "pool_saturated":
        monkeypatch.setattr(
            usb_driver.bounded_portaudio_pool, "submit_tracked_sync", submit
        )
    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", fallback)
    driver = usb_driver.UsbAudioDriver(
        backend=backend, serial_port="COM3", monotonic=virtual_clock
    )
    with pytest.raises(usb_driver.AudioTopologyUnavailableError) as raised:
        await driver._select_devices_bounded(direction="rx")
    detail = usb_driver.classify_audio_start_failure(raised.value)
    assert detail.pairing_check == "device_tree_read_budget_exceeded"
    assert detail.tree_overrun == usb_driver.UsbTreeOverrun(cause, 125)


@pytest.mark.parametrize("age,uses_cache", [(30, True), (601, False)])
async def test_tree_overrun_reuses_only_recent_good_tree(
    monkeypatch, virtual_clock, age, uses_cache, caplog
):
    import subprocess

    from rigplane.audio import _usb_raw_windows, usb_driver

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    fail = False

    read = _usb_raw_windows.read_raw_windows

    def reader(timeout):
        if fail:
            virtual_clock.advance(0.125)
            raise subprocess.TimeoutExpired("topology", timeout)
        return read(timeout)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", reader)
    driver = usb_driver.UsbAudioDriver(
        backend=backend, serial_port="COM3", monotonic=virtual_clock
    )
    cached_at = virtual_clock()
    first = await driver._select_devices_bounded(direction="rx")
    assert tuple(device.index for device in first) == (1, 5)
    virtual_clock.advance(age)
    fail = True
    if uses_cache:
        second = await driver._select_devices_bounded(direction="rx")
        assert tuple(device.index for device in second) == tuple(
            device.index for device in first
        )
        assert "source=last_good" in caplog.text
        # Same float arithmetic as the driver: int() truncates, so a literal
        # age * 1000 + 125 is off by one for some clock start values.
        age_ms = int((virtual_clock() - cached_at) * 1000)
        assert abs(age_ms - (age * 1000 + 125)) <= 1
        assert f"age_ms={age_ms}" in caplog.text
    else:
        with pytest.raises(usb_driver.AudioTopologyUnavailableError) as raised:
            await driver._select_devices_bounded(direction="rx")
        assert usb_driver.classify_audio_start_failure(raised.value).tree_overrun == (
            usb_driver.UsbTreeOverrun("native_pending", 125)
        )


async def test_cached_tree_does_not_select_missing_endpoint(monkeypatch, virtual_clock):
    import subprocess

    from rigplane.audio import _usb_raw_windows, usb_driver

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    fail = False

    read = _usb_raw_windows.read_raw_windows

    def reader(timeout):
        if fail:
            virtual_clock.advance(0.125)
            raise subprocess.TimeoutExpired("topology", timeout)
        return read(timeout)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", reader)
    driver = usb_driver.UsbAudioDriver(
        backend=backend, serial_port="COM3", monotonic=virtual_clock
    )
    rx, _ = await driver._select_devices_bounded(direction="rx")
    backend._devices = [
        device for device in backend._devices if int(device.id) != rx.index
    ]
    fail = True
    with pytest.raises(usb_driver.AudioDeviceSelectionError) as raised:
        await driver._select_devices_bounded(direction="rx")
    tree = usb_driver.classify_audio_start_failure(raised.value).tree_overrun
    assert tree == usb_driver.UsbTreeOverrun("native_pending", 125, "last_good", 125)
    assert driver.selected_rx_device is None
    # MOR-6241: the playback device the cached tree named is still found.
    assert driver.selected_tx_device.index == 5


@virtual_clock
async def test_late_publish_preserves_the_attempts_captured_fallback(
    clock, monkeypatch
):
    from dataclasses import replace

    from test_web_usb_pairing_integration import _w3_padded_session
    from rigplane.audio import _usb_raw_windows, usb_driver

    backend, _ = _inject_windows(monkeypatch, _w3_padded_session())
    first = _usb_raw_windows.read_raw_windows(5)
    # The later inventory is nonempty but cannot locate COM3.
    late = replace(first, devnodes=first.devnodes[:1])
    reads = iter([first, late])
    release = Event()

    def reader(_timeout):
        tree = next(reads)
        if tree is late:
            wait_until(release.is_set)
        return tree

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", reader)
    driver = usb_driver.UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        monotonic=clock,
        usb_identity=get_radio_profile("IC-7300").usb_identity,
    )
    rx, tx = await driver._select_devices_bounded(direction="rx")
    assert (rx.index, tx.index) == (2, 6)

    wait = usb_driver._UsbTreeRead.wait

    async def publish_after_deadline(flight, timeout):
        clock.advance(timeout + 0.125)
        release.set()
        assert await wait(flight, timeout) is late
        assert driver._last_good_tree[3] is late
        return late

    monkeypatch.setattr(usb_driver._UsbTreeRead, "wait", publish_after_deadline)
    try:
        rx, tx = await driver._select_devices_bounded(direction="rx")
    finally:
        release.set()
    assert (rx.index, tx.index) == (2, 6)
    assert driver._last_good_tree[3] is late
    next_tree, _, overrun = await driver._read_usb_tree_bounded(
        ("Windows", "COM3", driver._selection_generation), driver._config, 5
    )
    assert next_tree is late
    assert overrun is None


@pytest.mark.parametrize("fallback", [False, True], ids=["native", "powershell"])
@pytest.mark.parametrize("warm", [False, True], ids=["cold", "prefetched"])
@virtual_clock
async def test_late_tree_is_shared_and_reused_on_retry(
    clock, monkeypatch, caplog, fallback, warm
):
    from rigplane.audio import _usb_raw_windows, usb_driver
    from test_web_usb_pairing_integration import _w3_padded_session

    backend, _ = _inject_windows(monkeypatch, _w3_padded_session())
    read = _usb_raw_windows.read_raw_windows
    entered, release = Event(), Event()
    calls = []

    def blocked(timeout_s):
        calls.append(timeout_s)
        if fallback:
            notify = _usb_raw_windows._fallback_started.get()
            assert notify is not None
            notify()
        entered.set()
        wait_until(release.is_set)
        return read(timeout_s)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", blocked)
    driver = usb_driver.UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        monotonic=clock,
        usb_identity=get_radio_profile("IC-7300").usb_identity,
    )
    if warm:
        driver.warm_usb_tree()
    waiting = []
    wait = usb_driver._UsbTreeRead.wait

    async def observed(flight, timeout):
        waiting.append((flight, timeout))
        return await wait(flight, timeout)

    monkeypatch.setattr(usb_driver._UsbTreeRead, "wait", observed)
    rx = asyncio.create_task(driver.start_rx(lambda _: None))
    tx = asyncio.create_task(driver._select_devices_bounded(direction="tx"))
    listing = asyncio.create_task(driver.audio_candidates())
    try:
        await await_until(entered.is_set)
        await await_until(lambda: len(waiting) == 3)
        assert [timeout for _, timeout in waiting] == [5.0] * 3
        flight = waiting[0][0]
        assert all(read is flight for read, _ in waiting)
        assert len(calls) == 1 and calls[0] > 5.0

        await clock.elapse(5.0)
        with pytest.raises(usb_driver.AudioTopologyUnavailableError) as raised:
            await rx
        with pytest.raises(usb_driver.AudioTopologyUnavailableError):
            await tx
        assert (await listing).source == "name_heuristic"
        detail = usb_driver.classify_audio_start_failure(raised.value)
        assert detail.pairing_check == "device_tree_read_budget_exceeded"
        cause = "powershell_fallback" if fallback else "native_pending"
        assert detail.tree_overrun == usb_driver.UsbTreeOverrun(cause, 5000)

        await clock.elapse(1.0)
        release.set()
        await await_until(flight.future.done)
        with caplog.at_level("INFO", logger=usb_driver.__name__):
            await driver.start_rx(lambda _: None)
        assert driver.rx_running
        assert driver.selected_rx_device.index == 2
        assert "source=last_good" in caplog.text
        assert len(calls) == 1
    finally:
        release.set()
        await asyncio.gather(rx, tx, listing, return_exceptions=True)
        if waiting:
            await await_until(waiting[0][0].future.done)
        await driver.stop_rx()


@pytest.mark.parametrize("rebind", ["port", "generation", "config"])
async def test_rebound_driver_discards_late_tree(monkeypatch, rebind):
    from dataclasses import replace

    from rigplane.audio import _usb_raw_windows, usb_driver

    backend, _ = _inject_windows(monkeypatch, _w3_session())
    read = _usb_raw_windows.read_raw_windows
    entered, release = Event(), Event()
    calls = 0

    def blocked(timeout_s):
        nonlocal calls
        calls += 1
        entered.set()
        wait_until(release.is_set)
        return read(timeout_s)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", blocked)
    driver = usb_driver.UsbAudioDriver(backend=backend, serial_port="COM3")
    driver.warm_usb_tree()
    flight = driver._usb_tree_read
    assert flight is not None
    try:
        await await_until(entered.is_set)
        if rebind == "config":
            driver._config = replace(driver._config, sample_rate=24_000)
        else:
            driver.set_serial_port("COM7")
            if rebind == "generation":
                driver.set_serial_port("COM3")
        assert driver._usb_tree_read is flight
    finally:
        release.set()
        await await_until(flight.future.done)
    assert driver._last_good_tree is None
    assert calls == 1


async def test_warm_read_leaves_worker_capacity_for_foreground(monkeypatch):
    from rigplane.audio import usb_driver

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    monkeypatch.setattr(usb_driver, "_CAPTURE_OPEN_MAX_WORKERS", 2)
    driver = usb_driver.UsbAudioDriver(backend=backend, serial_port="COM3")
    driver.warm_usb_tree()
    assert driver._usb_tree_read is None
    await driver.start_rx(lambda _: None)
    try:
        assert driver.rx_running
        assert driver._last_good_tree is not None
    finally:
        await driver.stop_rx()


async def test_idle_wait_join_survives_a_cancelled_waiter(monkeypatch):
    """A waiter that leaves (cancelled: its client went away, a disconnect)
    must not cancel the shared, still-queued topology read — the next waiter
    joins the same read and gets its result (MOR-6056).

    The read stays queued and never starts: the pool submit is replaced by a
    plain Future. On the old join (``wait_for(wrap_future(...))``) the
    cancellation of the first waiting task propagated into the shared pool
    future and cancelled the read for everyone; this test then failed at
    ``assert not queued.cancelled()``.
    """
    from concurrent.futures import Future

    from rigplane.audio import usb_driver

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    queued: Future = Future()  # queued in the pool, not started

    monkeypatch.setattr(
        usb_driver.bounded_portaudio_pool,
        "submit_tracked_sync",
        lambda fn, *, reserve_workers=0: queued,
    )
    driver = usb_driver.UsbAudioDriver(backend=backend, serial_port="COM3")
    driver.warm_usb_tree()
    flight = driver._usb_tree_read
    assert flight is not None and not flight.future.done()

    # Observe the join itself: both the old wait_for(wrap_future(...)) and
    # the reused-waiter join reach asyncio.wrap_future when the waiter
    # starts waiting on the shared read.
    joined = asyncio.Event()
    wrap_future = asyncio.wrap_future

    def observed_wrap(cfut, *, loop=None):
        if cfut is queued:
            joined.set()
        return wrap_future(cfut, loop=loop)

    monkeypatch.setattr(asyncio, "wrap_future", observed_wrap)

    first = asyncio.create_task(driver.wait_usb_tree_read_idle())
    await await_until(joined.is_set)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    # The leaving waiter must not have cancelled the shared read.
    assert not queued.cancelled()

    second = asyncio.create_task(driver.wait_usb_tree_read_idle())
    await asyncio.sleep(0)  # bare loop turn: let the second waiter join
    queued.set_result(None)  # the queued read finally runs and finishes
    await await_until(second.done)
    second.result()  # raises if the join failed
    read = driver._usb_tree_read
    assert read is None or read.future.done()


@pytest.mark.parametrize("failure", ["none", "empty", "exception"])
async def test_first_rx_retries_completed_failed_warm_read(monkeypatch, failure):
    from subprocess import TimeoutExpired

    from rigplane.audio import _usb_raw_windows, usb_driver

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    good = _usb_raw_windows.read_raw_windows(5)
    calls = []

    def read_tree(timeout):
        calls.append(timeout)
        if len(calls) > 1:
            return good
        if failure == "exception":
            raise TimeoutExpired("USB tree", timeout)
        if failure == "empty":
            return _usb_raw_windows.RawWindows("cfgmgr32", ())
        return None

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", read_tree)
    driver = usb_driver.UsbAudioDriver(backend=backend, serial_port="COM3")
    driver.warm_usb_tree()
    flight = driver._usb_tree_read
    assert flight is not None
    await await_until(flight.future.done)
    assert driver._last_good_tree is None

    try:
        await driver.start_rx(lambda _: None)
        assert driver.rx_running
        assert len(calls) == 2
        assert driver._last_good_tree[3] is good
    finally:
        await driver.stop_rx()


async def test_saturated_pool_reports_overrun_when_pairing_cannot_run(
    monkeypatch, virtual_clock
):
    from rigplane.audio import usb_driver

    backend, _ = _inject_windows(monkeypatch, _w3_session())

    async def bounded(fn, *, what, **_kwargs):
        if what != "device enumeration" or usb_driver.bounded_portaudio_pool.inflight:
            raise usb_driver.AudioWorkerPoolSaturatedError("full")
        result = fn()
        monkeypatch.setattr(usb_driver.bounded_portaudio_pool, "inflight", 1)
        return result

    def full(_fn, *, reserve_workers):
        raise usb_driver.AudioWorkerPoolSaturatedError("full")

    monkeypatch.setattr(usb_driver.bounded_portaudio_pool, "submit_tracked_sync", full)
    monkeypatch.setattr(usb_driver.bounded_portaudio_pool, "inflight", 0)
    monkeypatch.setattr(usb_driver.bounded_portaudio_pool, "run_bounded", bounded)
    driver = usb_driver.UsbAudioDriver(
        backend=backend, serial_port="COM3", monotonic=virtual_clock
    )
    with pytest.raises(usb_driver.AudioTopologyUnavailableError) as raised:
        await driver._select_devices_bounded(direction="rx")
    detail = usb_driver.classify_audio_start_failure(raised.value)
    assert detail.pairing_check == "device_tree_read_budget_exceeded"
    assert detail.tree_overrun == usb_driver.UsbTreeOverrun("pool_saturated", 0)


async def test_empty_windows_topology_candidates_roundtrip(monkeypatch):
    import subprocess

    from rigplane.audio import _usb_raw_windows
    from rigplane.audio.usb_driver import (
        UsbAudioDriver,
        audio_start_failure_details,
        classify_audio_start_failure,
    )

    session = _w3_session()
    recorded = session["raw"]["portaudio"]["devices"]
    devices = [
        dict(
            recorded[0],
            index=i,
            name=f"Unused {i}",
            max_input_channels=0,
            max_output_channels=0,
        )
        for i in range(7)
    ]
    for record in recorded:
        devices[record["index"]] = record
    session["raw"]["portaudio"]["devices"] = devices
    backend, _ = _inject_windows(monkeypatch, session)
    read = _usb_raw_windows.read_raw_windows
    topology_reads = 0

    def timed_out(timeout):
        nonlocal topology_reads
        topology_reads += 1
        if topology_reads == 1:
            raise subprocess.TimeoutExpired("topology", timeout)
        return read(timeout)

    monkeypatch.setattr(_usb_raw_windows, "read_raw_windows", timed_out)
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    with pytest.raises(RuntimeError) as raised:
        await driver.start_rx(lambda _frame: None)
    reason, choices = audio_start_failure_details(raised.value)
    assert reason == "usb_topology_unavailable"
    assert (
        classify_audio_start_failure(raised.value).pairing_check
        == "device_tree_read_budget_exceeded"
    )
    assert {(c.portaudio_index, c.direction) for c in choices} >= {
        (1, "capture"),
        (2, "capture"),
        (5, "render"),
        (6, "render"),
    }
    assert all(
        c.stable_id.startswith(c.hostapi + "|name:") and not c.near_radio
        for c in choices
    )
    rx = next(c for c in choices if c.portaudio_index == 2 and c.direction == "capture")
    tx = next(c for c in choices if c.portaudio_index == 6 and c.direction == "render")
    selected = UsbAudioDriver(
        backend=backend,
        serial_port="COM3",
        rx_device=rx.stable_id,
        tx_device=tx.stable_id,
    )
    await selected.start_rx(lambda _frame: None)
    try:
        assert (
            selected.selected_rx_device.index,
            selected.selected_tx_device.index,
        ) == (2, 6)
        assert topology_reads == 2
    finally:
        await selected.stop_rx()


def _mor5389_session(hostapi: str):
    from rigplane.audio._portaudio_enum import HostApiRecord

    # Synthetic names reproduce the counts and the single codec per host API.
    # Combining the lists for MME exercises duplicate host-API views of the codec.
    capture = (
        "Microphone (USB Audio CODEC )",
        "Microphone Array",
        "Webcam Microphone",
        "Headset Microphone",
    )
    render = (
        "Speakers (USB Audio CODEC )",
        "Built-in Speakers",
        "Display Audio",
        "Headset",
        "Digital Output",
    )
    lists = {
        "MME": (capture + ("Stereo Mix",), render + ("Virtual Speakers",)),
        "Windows WASAPI": (capture, render),
    }
    session = _synthetic_session()
    portaudio = session["raw"]["portaudio"]
    template = portaudio["devices"][1]
    devices = []
    hostapis = []
    hostapi_names = ("MME", "Windows WASAPI") if hostapi == "MME" else (hostapi,)
    for index, name in enumerate(hostapi_names):
        capture_names, render_names = lists[name]
        count = len(capture_names) + len(render_names)
        hostapis.append(asdict(HostApiRecord(index, name, count, -1, -1)))
        for flow, names in (("capture", capture_names), ("render", render_names)):
            for device_name in names:
                devices.append(
                    dict(
                        template,
                        index=len(devices),
                        name=device_name,
                        hostapi=index,
                        max_input_channels=2 if flow == "capture" else 0,
                        max_output_channels=2 if flow == "render" else 0,
                    )
                )
    portaudio.update(devices=devices, hostapis=hostapis)
    return session


@pytest.mark.parametrize("model", ["IC-9700", "IC-7300", "FTX-1"])
@pytest.mark.parametrize(
    "condition,category,reason,check,hostapi,count",
    [
        (
            "read-error",
            "usb_topology_unavailable",
            "unavailable",
            "device_tree_read_failed",
            "MME",
            11,
        ),
        (
            "empty-tree",
            "usb_topology_unavailable",
            "unavailable",
            "device_tree_empty",
            "MME",
            11,
        ),
        (
            "root-hub",
            "usb_topology_unavailable",
            "containment_unproven",
            "serial_parent_is_root_hub",
            "Windows WASAPI",
            9,
        ),
        (
            "no-com-label",
            "usb_topology_unavailable",
            "serial_not_found",
            "serial_port_missing",
            "Windows WASAPI",
            9,
        ),
        (
            "detached-endpoints",
            "usb_topology_unavailable",
            "no_codec",
            "no_usb_owner_for_both_flows_in_hub",
            "Windows WASAPI",
            9,
        ),
    ],
)
async def test_mor5389_candidate_shape_reports_the_failed_check(
    monkeypatch, model, condition, category, reason, check, hostapi, count
):
    from rigplane.audio.usb_driver import (
        UsbAudioDriver,
        audio_candidate_name_class,
        classify_audio_start_failure,
    )

    session = _mor5389_session(hostapi)
    rows = session["raw"]["windows"]["devnodes"]
    if condition == "empty-tree":
        rows.clear()
    elif condition == "no-com-label":
        rows[2]["friendly_name"] = "USB Serial"
    elif condition == "root-hub":
        rows[0]["instance_id"] = r"USB\ROOT_HUB30\synthetic"
        rows[1]["parent_id"] = rows[0]["instance_id"]
        rows[2]["parent_id"] = rows[0]["instance_id"]
    elif condition == "detached-endpoints":
        for endpoint in rows[4:6]:
            endpoint["parent_id"] = "ROOT"
    backend, _ = _inject_windows(monkeypatch, session)
    if condition == "read-error":

        def fail_read(timeout_s):
            raise OSError("synthetic devnode read failure")

        monkeypatch.setattr(
            "rigplane.audio._usb_raw_windows.read_raw_windows", fail_read
        )
    driver = UsbAudioDriver(
        AudioDeviceConfig(
            capture_mode=(
                "exclusive-preferred" if hostapi == "Windows WASAPI" else "shared"
            )
        ),
        backend=backend,
        serial_port="COM3",
        usb_identity=get_radio_profile(model).usb_identity,
    )
    with pytest.raises(RuntimeError) as raised:
        await driver.start_rx(lambda _frame: None)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason, detail.pairing_check) == (
        category,
        reason,
        check,
    )
    assert detail.listed is not None
    assert len(detail.listed) == count
    assert all(c.hostapi == hostapi and not c.near_radio for c in detail.listed)
    codec_directions = [
        c.direction
        for c in detail.listed
        if audio_candidate_name_class(c.display_name) == "usb_audio_codec"
    ]
    assert sorted(codec_directions) == ["capture", "render"]
    assert driver.selected_rx_device is driver.selected_tx_device is None
    assert not backend.rx_streams


@pytest.mark.parametrize("serial_name", ["Serial (COM3)", "Radio COM3"])
def test_windows_public_resolver_uses_shared_rule_for_cmedia_shape(
    monkeypatch, serial_name
):
    from rigplane.usb_audio_resolve import resolve_audio_for_serial_port

    session = _synthetic_session(codec=("0D8C", "0012"))
    # Synthetic composite device: serial and audio functions have one owner.
    rows = session["raw"]["windows"]["devnodes"]
    audio = next(row for row in rows if row["class_name"] == "MEDIA")
    serial = next(row for row in rows if row["class_name"] == "Ports")
    serial["instance_id"] = r"USB\VID_0D8C&PID_0012&MI_00\S"
    serial["parent_id"] = audio["instance_id"]
    serial["friendly_name"] = serial_name
    for row, index, name in (
        (rows[4], 1, "Microphone (C-Media USB Audio Device)"),
        (rows[5], 5, "Speakers (C-Media USB Audio Device)"),
    ):
        row["friendly_name"] = name
        session["raw"]["portaudio"]["devices"][index]["name"] = name[:31]
    _, sd = _inject_windows(monkeypatch, session)
    result = resolve_audio_for_serial_port("COM3", sounddevice_module=sd)
    assert result is not None
    assert (result.rx_device_index, result.tx_device_index) == (1, 5)


@pytest.mark.parametrize("index", [1, 5])
async def test_driver_refuses_pair_indices_missing_from_backend(monkeypatch, index):
    """MOR-6241: only the direction whose pair index is gone refuses; the
    other one starts. Index 1 is the pair's capture device, 5 its playback."""
    from rigplane.audio.usb_driver import (
        AudioDeviceSelectionError,
        UsbAudioDriver,
        classify_audio_start_failure,
    )

    backend, _ = _inject_windows(monkeypatch, _w1_session())
    devices = [device for device in backend.list_devices() if int(device.id) != index]
    monkeypatch.setattr(backend, "list_devices", lambda: devices)
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    missing = "rx" if index == 1 else "tx"
    try:
        if missing == "tx":
            # Only the playback device is gone: receive starts all the same.
            await driver.start_rx(lambda _frame: None)
        with pytest.raises(
            AudioDeviceSelectionError, match="enumerated audio devices"
        ) as raised:
            if missing == "rx":
                await driver.start_rx(lambda _frame: None)
            else:
                await driver.start_tx()
        detail = classify_audio_start_failure(raised.value)
        assert (detail.detail_reason, detail.missing_direction) == (
            "topology_mismatch",
            missing,
        )
        assert len(backend.rx_streams) == (0 if missing == "rx" else 1)
        assert not backend.tx_streams
        assert not driver.tx_running
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


@pytest.mark.parametrize(
    "reason,category",
    [
        ("unavailable", "usb_topology_unavailable"),
        ("serial_not_found", "usb_topology_unavailable"),
        ("topology_incomplete", "usb_topology_unavailable"),
        ("containment_unproven", "usb_topology_unavailable"),
        ("serial_ambiguous", "usb_ambiguous"),
        ("no_codec", "usb_topology_unavailable"),
        ("codec_ambiguous", "usb_ambiguous"),
        ("codec_identity_mismatch", "usb_topology_unavailable"),
        ("contested", "usb_ambiguous"),
        ("endpoint_names", "usb_topology_names"),
    ],
)
def test_pairing_exception_keeps_each_public_failure_category(reason, category):
    from rigplane.audio._usb_pairing import WindowsAudioTopologyError
    from rigplane.audio.usb_driver import audio_start_failure_reason

    refusal = PairRefused(reason, category, (), ("refused:" + reason,))
    error = WindowsAudioTopologyError(refusal)
    assert (error.reason, error.evidence, error.candidates) == (
        reason,
        refusal.evidence,
        refusal.candidates,
    )
    assert audio_start_failure_reason(error) == category


def test_windows_refusal_exceptions_are_public_shim_exports():
    from rigplane.audio import _usb_pairing, _usb_resolve
    from rigplane.usb_audio_resolve import (
        WindowsAudioAmbiguityError,
        WindowsAudioEndpointNameError,
        WindowsAudioTopologyError,
    )

    for error_type in (
        WindowsAudioTopologyError,
        WindowsAudioAmbiguityError,
        WindowsAudioEndpointNameError,
    ):
        assert getattr(_usb_pairing, error_type.__name__) is error_type
        assert error_type.__name__ in _usb_resolve.__all__
        assert issubclass(error_type, WindowsAudioTopologyError)


@pytest.mark.parametrize("entrypoint", ["bounded_driver", "resolver"])
@pytest.mark.parametrize(
    "reason,category,error_name",
    [
        ("serial_not_found", "usb_topology_unavailable", "WindowsAudioTopologyError"),
        ("serial_ambiguous", "usb_ambiguous", "WindowsAudioAmbiguityError"),
        ("endpoint_names", "usb_topology_names", "WindowsAudioEndpointNameError"),
    ],
)
async def test_public_refusal_subclass_matches_wire_reason(
    monkeypatch, entrypoint, reason, category, error_name
):
    from rigplane.audio import _usb_pairing
    from rigplane.audio.usb_driver import UsbAudioDriver, audio_start_failure_reason
    import rigplane.usb_audio_resolve as public

    backend, sd = _inject_windows(monkeypatch, _w1_session())
    candidates = pair(adapt_windows(_w1_session()), "missing", None).candidates
    refusal = PairRefused(reason, category, candidates, ("refused:" + reason,))
    monkeypatch.setattr(_usb_pairing, "pair", lambda *args: refusal)

    with pytest.raises(public.WindowsAudioTopologyError) as raised:
        if entrypoint == "resolver":
            public.resolve_audio_for_serial_port("COM3", sounddevice_module=sd)
        else:
            driver = UsbAudioDriver(backend=backend, serial_port="COM3")
            await driver.start_rx(lambda _frame: None)

    error = raised.value
    assert type(error) is getattr(public, error_name)
    assert error.refusal is refusal
    assert (error.reason, error.evidence, error.candidates) == (
        reason,
        refusal.evidence,
        candidates,
    )
    assert str(error) == (
        "USB audio parents do not match the serial radio or "
        "cannot establish a unique same-host-API pair "
        f"({reason}); select explicit RX/TX devices."
    )
    assert audio_start_failure_reason(error) == category
    assert not backend.rx_streams
