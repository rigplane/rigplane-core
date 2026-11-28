"""Native-reader fixtures; Linux sysfs cases are synthetic, not hardware-verified."""

import asyncio
import ctypes
from importlib import import_module
import json
from pathlib import Path
import plistlib
import struct
import subprocess
from threading import Event, get_ident
from unittest.mock import Mock

import pytest

from rigplane.testing.timing import VirtualClock, await_until, virtual_clock


async def _settle_shared_pool() -> None:
    """Wait until the module-singleton pool has settled every tracked operation.

    Virtual-clock replacement for ``_portaudio_pool_helpers.drain_pool``
    (MOR-4075): ``drain_pool`` parks on ``asyncio.sleep``, a virtual timer
    nobody advances here, so it would hang to the watchdog. Pool completions
    arrive from real worker threads, so this waits on the real event with
    ``await_until`` instead of advancing the clock. The ``inflight``-zero
    guarantee is the same one ``drain_pool`` documents.
    """
    from rigplane.audio.usb_driver import bounded_portaudio_pool

    await await_until(
        lambda: bounded_portaudio_pool.inflight == 0,
        timeout=5.0,
        description="PortAudio pool to drain",
    )


def test_macos_records_tree_serial_ancestry_and_audio_uid(monkeypatch):
    raw = import_module("rigplane.audio._usb_raw_macos")
    codec = dict(
        IORegistryEntryName="Codec",
        IORegistryEntryID=4,
        locationID=0x3121400,
        idVendor=0x1234,
        idProduct=2,
        bDeviceClass=0,
        **{"USB Product Name": "USB Audio CODEC", "USB Vendor Name": "Vendor"},
    )
    serial = dict(
        IORegistryEntryName="Serial",
        IORegistryEntryID=3,
        locationID=0x3121300,
        idVendor=0x1234,
        idProduct=1,
        bDeviceClass=2,
        **{"USB Serial Number": "SECRET"},
    )
    hub = dict(
        IORegistryEntryName="Hub",
        IORegistryEntryID=2,
        locationID=0x3121000,
        idVendor=0x1234,
        idProduct=3,
        bDeviceClass=9,
        IORegistryEntryChildren=[serial, codec],
    )
    usb = dict(
        IORegistryEntryName="Root", IORegistryEntryID=1, IORegistryEntryChildren=[hub]
    )
    service = {
        **serial,
        "IORegistryEntryChildren": [
            dict(
                IORegistryEntryName="Interface",
                IORegistryEntryID=5,
                idVendor=0x1234,
                idProduct=1,
                bInterfaceClass=10,
                IORegistryEntryChildren=[
                    dict(
                        IORegistryEntryName="IOSerialBSDClient",
                        IORegistryEntryID=6,
                        IOObjectClass="IOSerialBSDClient",
                        IOCalloutDevice="/dev/cu.usbSECRET",
                        IODialinDevice="/dev/tty.usbSECRET",
                    )
                ],
            )
        ],
    }
    audio = [
        dict(
            device_id=42,
            uid="AppleUSBAudioEngine:Vendor:Codec:3121400:2",
            name="USB Audio CODEC",
            transport_type=0x75736220,
            input_channels=2,
            output_channels=2,
        )
    ]
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, plistlib.dumps(usb)),
            subprocess.CompletedProcess([], 0, plistlib.dumps([service])),
        ]
    )
    monkeypatch.setattr(raw.subprocess, "run", run)
    monkeypatch.setattr(raw, "_read_coreaudio", lambda: (audio, []))
    result = raw.read_raw_macos(5).to_json_dict()
    assert result["unavailable"] == []
    nodes = {n["registry_id"]: n for n in result["usb_devices"]}
    assert nodes[2]["is_hub"] is True
    assert nodes[3]["is_hub"] is False
    assert nodes[3]["parent_registry_id"] == nodes[4]["parent_registry_id"] == 2
    assert nodes[3]["serial_number"] == "SECRET"
    assert nodes[4]["location_id"] == 0x3121400
    assert nodes[4]["vendor_id"] == 0x1234
    assert nodes[4]["product"] == "USB Audio CODEC"
    assert len({n["registry_path"] for n in nodes.values()}) == 3
    assert {n["device"] for n in result["serial_devices"]} == {
        "/dev/cu.usbSECRET",
        "/dev/tty.usbSECRET",
    }
    assert {n["usb_registry_id"] for n in result["serial_devices"]} == {3}
    assert result["audio_devices"] == audio
    assert f"{nodes[4]['location_id']:x}" in audio[0]["uid"]
    assert all(0 < call.kwargs["timeout"] <= 5 for call in run.call_args_list)
    assert run.call_count == 2


@pytest.mark.parametrize(
    "failure",
    [OSError("absent"), subprocess.TimeoutExpired("ioreg", 1), ValueError("malformed")],
)
def test_macos_source_failures_are_unavailable(monkeypatch, failure):
    raw = import_module("rigplane.audio._usb_raw_macos")
    monkeypatch.setattr(raw.subprocess, "run", Mock(side_effect=failure))
    monkeypatch.setattr(raw, "_read_coreaudio", Mock(side_effect=failure))
    result = raw.read_raw_macos(1).to_json_dict()
    assert (
        result["usb_devices"]
        == result["serial_devices"]
        == result["audio_devices"]
        == []
    )
    assert {item["part"] for item in result["unavailable"]} == {
        "macos:usb",
        "macos:serial",
        "macos:coreaudio",
    }


def test_macos_malformed_plist_does_not_discard_other_sources(monkeypatch):
    raw = import_module("rigplane.audio._usb_raw_macos")
    monkeypatch.setattr(
        raw.subprocess,
        "run",
        Mock(
            side_effect=[
                subprocess.CompletedProcess([], 0, b"not a plist"),
                subprocess.CompletedProcess([], 0, plistlib.dumps([])),
            ]
        ),
    )
    monkeypatch.setattr(raw, "_read_coreaudio", lambda: ([], []))
    result = raw.read_raw_macos(1)
    assert [item["part"] for item in result.unavailable] == ["macos:usb"]


@pytest.mark.timeout(10)
@virtual_clock(inline_threads=False)
async def test_coreaudio_timeout_is_unavailable_without_blocking_loop(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stuck CoreAudio load ends unavailable without stalling the loop.

    Virtual-clock (MOR-4075): both modules on the deadline path read the
    shared clock — ``scope_to`` points ``usb_driver`` (the pool's bounded
    wait) at it, and the same views reach ``_usb_raw_macos`` (the capture
    deadline, which imports ``time`` but not ``asyncio``) through the probe
    pattern from ``test_radio_poller_coverage``. A reader descheduled past
    the real 0.15 s can therefore no longer shrink ``remaining`` to zero
    before the CoreAudio call is even submitted: the deadline only moves
    when the test advances it. The pool worker itself parks in a real OS
    wait no virtual ``elapse`` can fire, so the loader reaching its block
    and the bounded read settling are awaited as real worker-thread events
    with ``await_until`` (original 2 s / 1 s bounds kept), with
    ``clock.elapse`` moving virtual time past the production deadline in
    between so the wait bound and the post-wait deadline check agree.
    ``inline_threads=False`` keeps those thread hops real so a blocking
    gate inlined onto the loop thread can never wedge it. Every assertion
    keeps its meaning: empty audio devices, the ``TimeoutError`` unavailable
    entry, and ``inflight`` still counting the abandoned call.
    """
    from types import SimpleNamespace

    from rigplane.audio import _usb_raw_macos as raw
    from rigplane.audio import usb_driver
    from rigplane.audio.usb_driver import bounded_portaudio_pool

    clock.scope_to(monkeypatch, usb_driver)
    probe = SimpleNamespace(time=None, asyncio=None)
    clock.scope_to(monkeypatch, probe)
    monkeypatch.setattr(raw, "time", probe.time)

    entered, release = Event(), Event()
    caller = get_ident()
    monkeypatch.setattr(
        raw.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, plistlib.dumps([])),
    )

    def blocked():
        assert get_ident() != caller
        entered.set()
        assert release.wait(5)
        return object()

    monkeypatch.setattr(raw, "_load_coreaudio", blocked)
    task = asyncio.create_task(asyncio.to_thread(raw.read_raw_macos, 0.15))
    try:
        await await_until(
            entered.is_set,
            timeout=2.0,
            description="CoreAudio loader to block on the pool worker",
        )
        await clock.elapse(0.2)
        await await_until(
            task.done,
            timeout=1.0,
            description="bounded CoreAudio read to time out",
        )
        result = await task
        assert result.audio_devices == ()
        assert result.unavailable == (
            {"part": "macos:coreaudio", "reason": "TimeoutError"},
        )
        assert bounded_portaudio_pool.inflight == 1
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await _settle_shared_pool()


async def test_coreaudio_reservation_cannot_leave_rejected_open_dirty(monkeypatch):
    from test_usb_pairing_macos import _inject_macos, _macos_session
    from rigplane.audio import usb_driver
    from rigplane.audio.backend import AudioDeviceId

    pool = usb_driver._BoundedPortAudioPool()
    backend, _ = _inject_macos(monkeypatch, _macos_session())
    stream = backend.open_rx(AudioDeviceId(2))
    start = stream.start(lambda frame: None)
    submit = pool.submit_tracked

    def reserve_then_submit(fn):
        pool.inflight = usb_driver._CAPTURE_OPEN_MAX_WORKERS
        return submit(fn)

    monkeypatch.setattr(pool, "submit_tracked", reserve_then_submit)
    try:
        with pytest.raises(usb_driver.AudioCaptureOpenTimeoutError):
            await pool.open_stream_bounded(
                stream,
                start,
                direction="rx",
                timeout=1,
                resources=frozenset({(2, "rx")}),
            )
        assert start.cr_frame is None
        assert pool._stream_resources == {}
        assert pool._opens == {}
        assert not stream.running
    finally:
        start.close()
        pool._executor.shutdown(wait=True)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_retired_audio_worker_cannot_uncount_fresh_work(asynchronous):
    from rigplane.audio import usb_driver

    pool = usb_driver._BoundedPortAudioPool()
    old_executor = pool._executor
    entered, release, fresh_entered, fresh_release = (Event() for _ in range(4))

    def blocked(ready, gate):
        ready.set()
        assert gate.wait(5)

    if asynchronous:
        old = pool.submit_tracked(lambda: blocked(entered, release))
    else:
        old = asyncio.create_task(
            asyncio.to_thread(
                pool.run_bounded_sync, lambda: blocked(entered, release), timeout=0.1
            )
        )
    fresh = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        if not asynchronous:
            with pytest.raises(TimeoutError):
                await old
        old_executor.shutdown(wait=False)
        pool.__init__()
        fresh = asyncio.create_task(
            asyncio.to_thread(
                pool.run_bounded_sync,
                lambda: blocked(fresh_entered, fresh_release),
                timeout=2,
            )
        )
        assert await asyncio.to_thread(fresh_entered.wait, 1)
        assert pool.inflight == 1
        release.set()
        await asyncio.to_thread(old_executor.shutdown, wait=True)
        if asynchronous:
            await old
            await asyncio.sleep(0)
        assert pool.inflight == 1
        fresh_release.set()
        await fresh
        await asyncio.to_thread(pool._executor.shutdown, wait=True)
        assert pool.inflight == 0
    finally:
        release.set()
        fresh_release.set()
        await asyncio.gather(
            old, *([fresh] if fresh is not None else []), return_exceptions=True
        )
        await asyncio.to_thread(old_executor.shutdown, wait=True)
        await asyncio.to_thread(pool._executor.shutdown, wait=True)


def test_coreaudio_ctypes_counts_buffers_and_reports_property_errors(monkeypatch):
    raw = import_module("rigplane.audio._usb_raw_macos")
    buf = raw._AudioBuffer
    offset = raw._AudioBufferList.mBuffers.offset

    def channels(*counts):
        return struct.pack("=I", len(counts)).ljust(offset, b"\0") + b"".join(
            bytes(buf(n, 0, None)) for n in counts
        )

    props = {
        (1, "dev#", "glob"): struct.pack("=II", 42, 43),
        (42, "tran", "glob"): struct.pack("=I", 0x75736220),
        (42, "slay", "inpt"): channels(1, 2),
        (42, "slay", "outp"): channels(2),
    }

    def get_property(obj, addr, qualifier_size, qualifier, size, data=None):
        address = addr._obj
        key = (
            obj.value,
            address.mSelector.to_bytes(4, "big").decode(),
            address.mScope.to_bytes(4, "big").decode(),
        )
        if key not in props:
            return -1
        value = props[key]
        size._obj.value = len(value)
        if data is not None:
            ctypes.memmove(data, value, len(value))
        return 0

    ca = Mock(
        AudioObjectGetPropertyDataSize=get_property,
        AudioObjectGetPropertyData=get_property,
    )
    monkeypatch.setattr(raw, "_load_coreaudio", lambda: ca)
    monkeypatch.setattr(
        raw,
        "_get_string_property",
        lambda ca, obj, selector: "uid" if selector == 0x75696420 else "Device",
    )
    devices, unavailable = raw._read_coreaudio()
    assert devices[0] == dict(
        device_id=42,
        uid="uid",
        name="Device",
        transport_type=0x75736220,
        input_channels=3,
        output_channels=2,
    )
    assert devices[1]["input_channels"] is None
    assert unavailable
    ca.AudioObjectGetPropertyDataSize = Mock(return_value=-1)
    with pytest.raises(OSError):
        raw._read_coreaudio()


def _linux_tree(root):
    bus = root / "bus/usb/devices"
    bus.mkdir(parents=True)
    hub = root / "devices/usb1/1-2"
    codec = hub / "1-2.1"
    serial = hub / "1-2.2"
    for node, device_class in ((hub, "09"), (codec, "00"), (serial, "02")):
        node.mkdir(parents=True, exist_ok=True)
        for name, value in dict(
            idVendor="1234",
            idProduct="5678",
            devpath=node.name,
            busnum="1",
            bDeviceClass=device_class,
            product="Device",
            manufacturer="Vendor",
            serial="SECRET",
        ).items():
            (node / name).write_text(value + "\n")
        (bus / node.name).symlink_to(node, target_is_directory=True)
    for node, name, cls in ((codec, "card2", "sound"), (serial, "ttyUSB0", "tty")):
        interface = node / f"{node.name}:1.0"
        interface.mkdir()
        (interface / "bInterfaceClass").write_text("01" if cls == "sound" else "ff")
        (bus / interface.name).symlink_to(interface, target_is_directory=True)
        classdir = root / "class" / cls / name
        classdir.mkdir(parents=True)
        (classdir / "device").symlink_to(interface, target_is_directory=True)
        if cls == "sound":
            (classdir / "id").write_text("CODEC\n")


def test_linux_records_attributes_interfaces_and_links(tmp_path, monkeypatch):
    raw = import_module("rigplane.audio._usb_raw_linux")
    _linux_tree(tmp_path)
    cards = " 2 [CODEC          ]: USB-Audio - USB Audio CODEC\n                      Vendor Codec\n"
    monkeypatch.setattr(raw, "_read_asound_cards", lambda: cards)
    result = raw.read_raw_linux(str(tmp_path), timeout_s=5).to_json_dict()
    assert result["unavailable"] == []
    assert result["asound_cards"] == cards
    nodes = {Path(n["path"]).name: n for n in result["usb_devices"]}
    assert nodes["1-2"]["is_hub"] is True
    assert nodes["1-2.1"]["parent"] == nodes["1-2"]["path"]
    assert nodes["1-2.2"]["parent"] == nodes["1-2"]["path"]
    assert nodes["1-2.1"]["interfaces"][0]["interface_class"] == "01"
    assert nodes["1-2.1"]["serial_number"] == "SECRET"
    assert nodes["1-2.1"]["vendor_id"] == "1234"
    assert nodes["1-2.1"]["busnum"] == "1"
    assert result["serial_devices"][0]["usb_device"] == nodes["1-2.2"]["path"]
    card = result["audio_devices"][0]
    assert card["usb_device"] == nodes["1-2.1"]["path"]
    assert card["usb_interface"].endswith("1-2.1:1.0")
    assert card["id"] == "CODEC"
    assert card["name"] == "USB Audio CODEC"
    assert str(tmp_path) not in json.dumps(result)


def test_linux_missing_sources_and_broken_links_are_unavailable(tmp_path, monkeypatch):
    raw = import_module("rigplane.audio._usb_raw_linux")
    monkeypatch.setattr(raw, "_read_asound_cards", Mock(side_effect=OSError("missing")))
    result = raw.read_raw_linux(str(tmp_path), timeout_s=5).to_json_dict()
    assert result["unavailable"]
    _linux_tree(tmp_path)
    (tmp_path / "class/tty/ttyUSB0/device").unlink()
    (tmp_path / "class/tty/ttyUSB0/device").symlink_to(tmp_path / "missing")
    result = raw.read_raw_linux(str(tmp_path), timeout_s=5).to_json_dict()
    assert any(item["part"].startswith("linux:tty") for item in result["unavailable"])
    assert len(result["usb_devices"]) == 3


def test_linux_virtual_tty_without_device_link_is_not_a_failure(tmp_path, monkeypatch):
    raw = import_module("rigplane.audio._usb_raw_linux")
    _linux_tree(tmp_path)
    (tmp_path / "class/tty/console").mkdir()
    (tmp_path / "class/tty/tty0").mkdir()
    monkeypatch.setattr(raw, "_read_asound_cards", lambda: "")
    result = raw.read_raw_linux(str(tmp_path), timeout_s=5)
    assert result.unavailable == ()
    assert [row["device"] for row in result.serial_devices] == ["/dev/ttyUSB0"]


@pytest.mark.parametrize("module", ["macos", "linux"])
@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_deadlines_fail_closed(module, timeout):
    raw = import_module(f"rigplane.audio._usb_raw_{module}")
    result = getattr(raw, f"read_raw_{module}")(timeout_s=timeout)
    assert result.unavailable
