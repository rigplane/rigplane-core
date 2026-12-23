"""One direction of a USB radio's audio must not need the other (MOR-6241).

Synthetic devices on the three desktop systems, profiles from the rig files
and the Linux lists customers reported; not hardware-verified.
"""

import pytest

from rigplane.audio import _usb_raw_linux, usb_driver
from rigplane.audio._portaudio_enum import (
    HostApiRecord,
    PortAudioDeviceRecord,
    PortAudioEnumeration,
    read_portaudio_enumeration,
)
from rigplane.audio._usb_adapt_linux import adapt_linux
from rigplane.audio._usb_raw_linux import RawLinux
from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
from rigplane.audio.usb_driver import (
    AudioDeviceSelectionError,
    UsbAudioDriver,
    classify_audio_start_failure,
    select_usb_audio_devices,
)
from rigplane.profiles import get_radio_profile

PROFILES = ("IC-7300", "FTX-1", "IC-7610")
SYSTEMS = ("Windows", "Darwin", "Linux")
CODECS = {"FTX-1": ("0D8C", "0016"), "IC-7300": ("08BB", "2901")}
"""The codec each declaring profile names in the rig file."""
PORT = "/dev/ttyUSB0"
LOUD = b"\x01\x00" * 480


def _info(index, name, inputs, outputs):
    return AudioDeviceInfo(
        id=AudioDeviceId(index),
        name=name,
        input_channels=inputs,
        output_channels=outputs,
    )


@pytest.fixture(autouse=True)
def _no_coreaudio_lookup(monkeypatch):
    monkeypatch.setattr(usb_driver, "_get_uid_map", lambda: {})


def _standalone(monkeypatch, system="Windows"):
    monkeypatch.setattr(usb_driver.platform, "system", lambda: system)


def _usb(info):
    return usb_driver._device_info_to_usb(info, {})


def _reason(exc):
    detail = classify_audio_start_failure(exc)
    return detail.detail_reason, detail.missing_direction


# --- 1. Saved and automatic selection without a topology ---------------------

CODEC_RX = _info(7, "USB Audio CODEC", 2, 0)
CODEC_TX = _info(7, "USB Audio CODEC", 0, 2)
WEBCAM = _info(3, "USB Webcam", 2, 0)
CASES = {
    "saved rx, saved tx missing": (
        [CODEC_RX],
        "7",
        "9",
        "rx",
        "override_not_found",
        "tx",
    ),
    "no playback device at all": (
        [CODEC_RX, WEBCAM],
        None,
        None,
        "rx",
        "no_tx_device",
        "tx",
    ),
    "saved tx, saved rx missing": (
        [CODEC_TX],
        "9",
        "7",
        "tx",
        "override_not_found",
        "rx",
    ),
    "no capture device at all": ([CODEC_TX], None, None, "tx", "no_rx_device", "rx"),
}


@pytest.mark.parametrize("system", SYSTEMS)
@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("case", sorted(CASES))
async def test_one_direction_starts_and_the_other_refuses_alone(
    monkeypatch, system, profile, case
):
    """Synthetic standalone devices; not hardware-verified."""
    devices, rx_device, tx_device, starts, reason, missing = CASES[case]
    _standalone(monkeypatch, system)
    backend = FakeAudioBackend(devices)
    driver = UsbAudioDriver(
        backend=backend,
        rx_device=rx_device,
        tx_device=tx_device,
        usb_identity=get_radio_profile(profile).usb_identity,
    )
    try:
        if starts == "rx":
            await driver.start_rx(lambda _frame: None)
            assert driver.selected_rx_device.index == 7
            assert driver.selected_tx_device is None
            refused = driver.start_tx
        else:
            await driver.start_tx()
            assert driver.selected_tx_device.index == 7
            assert driver.selected_rx_device is None
            refused = lambda: driver.start_rx(lambda _frame: None)  # noqa: E731
        with pytest.raises(AudioDeviceSelectionError) as raised:
            await refused()
        assert _reason(raised.value) == (reason, missing)
        assert raised.value.missing_direction == missing
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


@pytest.mark.parametrize(
    "devices,rx_device,tx_device,reason",
    [
        ([CODEC_RX], "7", "9", "override_not_found"),
        ([CODEC_RX], None, None, "no_tx_device"),
        ([CODEC_TX], None, None, "no_rx_device"),
        ([CODEC_TX], "9", "7", "override_not_found"),
    ],
)
def test_public_selection_stays_strict(devices, rx_device, tx_device, reason):
    """The public selector keeps raising when either side is missing."""
    with pytest.raises(AudioDeviceSelectionError) as raised:
        select_usb_audio_devices(
            [_usb(info) for info in devices], rx_device=rx_device, tx_device=tx_device
        )
    assert raised.value.detail_reason == reason


def test_public_selection_returns_the_same_device_both_ways():
    codec, webcam = _usb(_info(7, "USB Audio CODEC", 2, 2)), _usb(WEBCAM)
    assert select_usb_audio_devices([webcam, codec]) == (codec, codec)


# --- 2. Linux pairing: the lists customers reported --------------------------

# (direction, under the radio's hub, PortAudio index, name)
L1 = (  # FTX-1: receive was refused with no_codec
    ("capture", True, 5, "USB Audio Device: - (hw:1,0)"),
    ("capture+render", False, 0, "HDA Intel PCH: Analog (hw:0,0)"),
)
L2 = (  # IC-7610: receive was refused with no_codec
    ("capture", True, 3, "USB Audio CODEC: - (hw:1,0)"),
    ("render", False, 0, "HDA Intel PCH: HDMI 0 (hw:0,3)"),
    ("render", False, 1, "HDA Intel PCH: HDMI 1 (hw:0,7)"),
    ("render", False, 2, "HDA Intel PCH: HDMI 2 (hw:0,8)"),
    ("render", False, 4, "hdmi"),
    ("capture+render", False, 5, "pipewire"),
    ("capture+render", False, 6, "pulse"),
    ("capture+render", False, 7, "default"),
)
L3 = tuple(  # IC-7300: the radio's card lists render only
    ("render", *row[1:]) if row[1] else row for row in L2
)
L4 = tuple(row for row in L2 if not row[1])  # L2 without the radio's card
WEBCAM_ROW = ("capture", True, 3, "USB Video Device: - (hw:1,0)")
BOTH = ("pcmC1D0c", "pcmC1D0p")
CAPTURE_ONLY = ("pcmC1D0c",)


def _records(listing):
    return tuple(
        PortAudioDeviceRecord(
            index,
            name,
            0,
            2 if "capture" in direction else 0,
            2 if "render" in direction else 0,
            48000.0,
            0.01,
            0.01,
            0.1,
            0.1,
        )
        for direction, _, index, name in listing
    )


def _raw(identity, cards):
    """One radio hub: its serial device and each (owner, VID, PID, name, pcm) card."""
    serial = next(iter(identity.serial_functions), None)
    usb = [
        {
            "path": "root",
            "parent": None,
            "devpath": "0",
            "is_hub": True,
            "vendor_id": "1D6B",
            "product_id": "0002",
        },
        {
            "path": "hub",
            "parent": "root",
            "devpath": "1",
            "is_hub": True,
            "vendor_id": "1D6B",
            "product_id": "0003",
        },
        {
            "path": "serial",
            "parent": "hub",
            "devpath": "2",
            "is_hub": False,
            "vendor_id": serial.vid if serial else "10C4",
            "product_id": serial.pid if serial else "EA60",
        },
    ]
    sound = [
        {
            "device": "card0",
            "path": "/devices/pci0000:00/0000:00:1f.3",
            "usb_device": None,
            "id": "PCH",
            "name": "HDA Intel PCH",
            "pcm": list(BOTH),
        }
    ]
    for number, (owner, vid, pid, name, pcm) in enumerate(cards, start=1):
        usb.append(
            {
                "path": owner,
                "parent": "hub",
                "devpath": str(number + 2),
                "is_hub": False,
                "vendor_id": vid,
                "product_id": pid,
            }
        )
        sound.append(
            {
                "device": f"card{number}",
                "path": owner + ":1.0",
                "usb_device": owner,
                "id": "DEVICE",
                "name": name,
                "pcm": list(pcm),
            }
        )
    return RawLinux(
        tuple(usb),
        ({"device": PORT, "usb_device": "serial", "path": "serial:1.0"},),
        tuple(sound),
        None,
        (),
    )


def _linux(monkeypatch, listing, profile, cards):
    identity = get_radio_profile(profile).usb_identity
    enumeration = PortAudioEnumeration(
        (HostApiRecord(0, "ALSA", len(listing), 5, 5),), _records(listing), 0, True
    )
    monkeypatch.setattr(usb_driver.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        _usb_raw_linux, "read_raw_linux", lambda **_: _raw(identity, cards)
    )
    monkeypatch.setattr(
        usb_driver, "_read_portaudio_enumeration", lambda _: enumeration
    )
    backend = FakeAudioBackend(
        [
            _info(index, name, 2 if "capture" in d else 0, 2 if "render" in d else 0)
            for d, _, index, name in listing
        ]
    )
    driver = UsbAudioDriver(backend=backend, serial_port=PORT, usb_identity=identity)
    return driver, backend


def _codec(profile, name, pcm):
    return ("codec", *CODECS.get(profile, ("1234", "5678")), name, pcm)


@pytest.mark.parametrize(
    "profile,listing,card,starts,want",
    [
        ("FTX-1", L1, _codec("FTX-1", "USB Audio Device", ()), "rx", 5),
        ("IC-7610", L2, _codec("IC-7610", "USB Audio CODEC", BOTH), "rx", 3),
        ("IC-7300", L3, _codec("IC-7300", "USB Audio CODEC", ()), "tx", 3),
    ],
)
async def test_linux_radio_card_listing_one_direction(
    monkeypatch, profile, listing, card, starts, want
):
    """The reported Linux lists (order of 22:09); not hardware-verified."""
    if profile == "IC-7610":
        assert not get_radio_profile(profile).usb_identity.audio_codec
    driver, backend = _linux(monkeypatch, listing, profile, [card] if card else [])
    try:
        if starts == "rx":
            await driver.start_rx(lambda _frame: None)
        else:
            await driver.start_tx()
        selected = (
            driver.selected_rx_device if starts == "rx" else driver.selected_tx_device
        )
        assert selected.index == want
        assert selected.name == next(
            name for _, near, index, name in listing if index == want
        )
        assert len(backend.rx_streams) == (1 if starts == "rx" else 0)
        assert len(backend.tx_streams) == (1 if starts == "tx" else 0)
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


@pytest.mark.parametrize(
    "profile,listing,card,starts,want,missing",
    [
        (
            "IC-7610",
            L2,
            _codec("IC-7610", "USB Audio CODEC", ()),
            "rx",
            "no_codec",
            None,
        ),
        (
            "IC-7300",
            L3,
            _codec("IC-7300", "USB Audio CODEC", ()),
            "rx",
            "no_rx_device",
            "rx",
        ),
        ("IC-7610", L4, None, "rx", "no_codec", None),
        ("IC-7610", L4, None, "tx", "no_codec", None),
        (
            "FTX-1",
            L1,
            _codec("FTX-1", "USB Audio Device", ()),
            "tx",
            "no_tx_device",
            "tx",
        ),
        pytest.param(
            "FTX-1",
            (WEBCAM_ROW,) + L2[1:],
            ("webcam", "046D", "0825", "USB Video Device", CAPTURE_ONLY),
            "rx",
            "no_codec",
            None,
            id="webcam, declared codec",
        ),
        pytest.param(
            "IC-7610",
            (WEBCAM_ROW,) + L2[1:],
            ("webcam", "046D", "0825", "USB Video Device", CAPTURE_ONLY),
            "rx",
            "no_codec",
            None,
            id="webcam, no declared codec",
        ),
    ],
)
async def test_linux_radio_card_refuses_with_the_direction_s_own_reason(
    monkeypatch, profile, listing, card, starts, want, missing
):
    """A webcam never becomes the radio's receiver; not hardware-verified."""
    driver, backend = _linux(monkeypatch, listing, profile, [card] if card else [])
    with pytest.raises(RuntimeError) as raised:
        if starts == "rx":
            await driver.start_rx(lambda _frame: None)
        else:
            await driver.start_tx()
    assert _reason(raised.value) == (want, missing)
    if want != "no_codec":
        assert "no_codec" not in str(raised.value)
    assert not (backend.rx_streams or backend.tx_streams or backend.duplex_streams)
    # The cache describes what was really found: the refused side is empty.
    refused = driver.selected_rx_device if starts == "rx" else driver.selected_tx_device
    assert refused is None
    other = driver.selected_tx_device if starts == "rx" else driver.selected_rx_device
    assert (other is None) == (missing is None)


# --- 3. Receive keeps running when transmit is refused -----------------------


@pytest.mark.parametrize("system", SYSTEMS)
async def test_tx_refused_while_rx_keeps_delivering_frames(monkeypatch, system):
    """Synthetic capture-only codec; not hardware-verified."""
    _standalone(monkeypatch, system)
    backend = FakeAudioBackend([CODEC_RX, WEBCAM])
    driver = UsbAudioDriver(backend=backend)
    frames: list[bytes] = []
    await driver.start_rx(frames.append)
    try:
        backend.rx_streams[0].inject_frame(LOUD)
        assert frames == [LOUD]
        with pytest.raises(AudioDeviceSelectionError) as raised:
            await driver.start_tx()
        assert _reason(raised.value) == ("no_tx_device", "tx")
        assert str(raised.value) == "No suitable TX USB audio device was found."
        assert driver.rx_running and not driver.tx_running
        assert driver.selected_tx_device is None
        frames.clear()
        backend.rx_streams[0].inject_frame(LOUD)
        assert frames == [LOUD]
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


# --- 4. The same device both ways on macOS keeps one duplex stream -----------


async def test_macos_same_device_keeps_one_duplex_stream(monkeypatch):
    """Synthetic duplex codec; not hardware-verified."""
    _standalone(monkeypatch, "Darwin")
    backend = FakeAudioBackend([_info(7, "USB Audio CODEC", 2, 2)])
    driver = UsbAudioDriver(backend=backend)
    try:
        await driver.start_rx(lambda _frame: None)
        await driver.start_tx()
        assert driver.duplex_mode == "exclusive"
        assert len(backend.duplex_streams) == 1
        assert not backend.tx_streams
        assert [stream.running for stream in backend.rx_streams] == [False]
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


# --- 5. The sysfs reader reports the card's own directions -------------------


def test_linux_reader_reports_the_card_s_own_directions(tmp_path, monkeypatch):
    """Synthetic sysfs; not hardware-verified."""
    from test_usb_pairing_linux import _linux_tree

    sd, _, codecs = _linux_tree(tmp_path, monkeypatch)
    enumeration = read_portaudio_enumeration(sd)
    raw = _usb_raw_linux.read_raw_linux(str(tmp_path))
    assert [row["pcm"] for row in raw.audio_devices] == [[]]
    assert adapt_linux(raw, enumeration).card_directions == ()
    (tmp_path / "class/sound/pcmC2D0p").mkdir()
    raw = _usb_raw_linux.read_raw_linux(str(tmp_path))
    assert [row["pcm"] for row in raw.audio_devices] == [["pcmC2D0p"]]
    assert adapt_linux(raw, enumeration).card_directions == ((codecs[0], ("render",)),)
    (tmp_path / "class/sound/pcmC2D0c").mkdir()
    raw = _usb_raw_linux.read_raw_linux(str(tmp_path))
    assert adapt_linux(raw, enumeration).card_directions == (
        (codecs[0], ("capture", "render")),
    )
