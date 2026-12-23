"""One direction of a USB radio's audio must not need the other (MOR-6241).

Synthetic devices on the three desktop systems, profiles from the rig files
and the Linux lists customers reported; not hardware-verified.
"""

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from rigplane.audio import _usb_raw_linux, _usb_raw_windows, usb_driver
from rigplane.audio._portaudio_enum import (
    HostApiRecord,
    PortAudioDeviceRecord,
    PortAudioEnumeration,
    read_portaudio_enumeration,
)
from rigplane.audio._usb_adapt_linux import adapt_linux
from rigplane.audio._usb_pairing import PairOk, PairRefused, pair
from rigplane.audio._usb_raw_linux import RawLinux
from rigplane.audio._usb_raw_windows import RawWindows
from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo, FakeAudioBackend
from rigplane.audio.usb_driver import (
    AudioDeviceSelectionError,
    AudioTopologyUnavailableError,
    UsbAudioDriver,
    _select_usb_audio_devices,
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
    serial = next(iter(identity.serial_functions), None) if identity else None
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


def _linux_topology(monkeypatch, listing, profile, cards):
    """The synthetic Linux lists behind the real reader and driver: its backend."""
    identity = get_radio_profile(profile).usb_identity if profile else None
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
    return FakeAudioBackend(
        [
            _info(index, name, 2 if "capture" in d else 0, 2 if "render" in d else 0)
            for d, _, index, name in listing
        ]
    )


def _linux(monkeypatch, listing, profile, cards):
    backend = _linux_topology(monkeypatch, listing, profile, cards)
    identity = get_radio_profile(profile).usb_identity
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


# --- 6. Windows with no device tree: the name fallback, per direction ------


def _windows_names(monkeypatch, devices):
    """Windows whose device tree cannot be read, so devices go by name."""
    enumeration = PortAudioEnumeration(
        (HostApiRecord(0, "MME", len(devices), -1, -1),),
        tuple(
            PortAudioDeviceRecord(
                int(info.id),
                info.name,
                0,
                info.input_channels,
                info.output_channels,
                48000.0,
                0.01,
                0.01,
                0.1,
                0.1,
            )
            for info in devices
        ),
        0,
        True,
    )
    _standalone(monkeypatch, "Windows")
    monkeypatch.setattr(
        _usb_raw_windows,
        "read_raw_windows",
        lambda timeout_s: RawWindows("cfgmgr32", ()),
    )
    monkeypatch.setattr(
        usb_driver, "_read_portaudio_enumeration", lambda _: enumeration
    )
    return FakeAudioBackend(devices)


PLAYBACK = _info(8, "USB Audio CODEC", 0, 2)
OTHER_PLAYBACK = _info(9, "Speakers (USB Audio Codec)", 0, 2)


@pytest.mark.parametrize(
    "devices,tx_reason",
    [
        ([CODEC_RX], "no_tx_device"),
        ([CODEC_RX, PLAYBACK, OTHER_PLAYBACK], "unavailable"),
    ],
    ids=["capture only", "two playback devices"],
)
async def test_windows_name_fallback_refuses_transmit_alone(
    monkeypatch, devices, tx_reason
):
    """Synthetic names with no Windows device tree; not hardware-verified."""
    backend = _windows_names(monkeypatch, devices)
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    try:
        await driver.start_rx(lambda _frame: None)
        assert driver.selected_rx_device.index == 7
        assert len(backend.rx_streams) == 1
        with pytest.raises(AudioDeviceSelectionError) as raised:
            await driver.start_tx()
        assert _reason(raised.value) == (tx_reason, "tx")
        if tx_reason == "unavailable":
            # Several are listed and none can be chosen: the refusal made
            # before, with what is listed, for this direction only.
            assert isinstance(raised.value, AudioTopologyUnavailableError)
            assert (
                classify_audio_start_failure(raised.value).reason
                == "usb_topology_unavailable"
            )
            assert {
                (candidate.portaudio_index, candidate.direction)
                for candidate in raised.value.candidates
            } >= {(8, "render"), (9, "render")}
        else:
            assert raised.value.candidates == ()
        assert driver.rx_running and not driver.tx_running
        assert driver.selected_tx_device is None
        assert not (backend.tx_streams or backend.duplex_streams)
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


async def test_windows_name_fallback_starts_transmit_without_a_capture_device(
    monkeypatch,
):
    """Synthetic playback-only listing; not hardware-verified."""
    backend = _windows_names(monkeypatch, [PLAYBACK])
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    try:
        await driver.start_tx()
        assert driver.selected_tx_device.index == 8
        assert len(backend.tx_streams) == 1
        with pytest.raises(AudioDeviceSelectionError) as raised:
            await driver.start_rx(lambda _frame: None)
        assert _reason(raised.value) == ("no_rx_device", "rx")
        assert driver.tx_running and not driver.rx_running
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


CODEC_UID = "{0.0.0.00000000}.{1usbcodec}"
ONE_UID = (CODEC_RX, PLAYBACK, _info(10, "USB Audio CODEC", 2, 2))
"""One UID listed as a capture-only, a playback-only and a both-directions record."""


def test_windows_name_fallback_takes_the_both_directions_record(monkeypatch):
    """Synthetic one UID listed three ways; not hardware-verified.

    Both directions name one device, so the answer is the one made before:
    the record carrying both directions is taken for both, not the
    capture-only one for receive and the playback-only one for transmit.
    """
    listed = tuple(replace(info, platform_uid=CODEC_UID) for info in ONE_UID)
    backend = _windows_names(monkeypatch, listed)
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    rx, tx = UsbAudioDriver._select_topology_devices(
        driver, [_usb(info) for info in listed], RawWindows("cfgmgr32", ()), "COM3"
    )
    assert (rx.index, tx.index) == (10, 10)


# --- 7. The pairing rule: a full codec wins, guesses are not made ----------

WEBCAM_CARD = ("webcam", "046D", "0825", "USB Video Device", CAPTURE_ONLY)
CODEC_RX_ONLY = ("capture", True, 3, "USB Audio Device: - (hw:1,0)")
IC705_LISTING = (CODEC_RX_ONLY,) + L2[1:]
"""The IC-705's card listing capture only, beside a computer's own devices."""


def _declared(profile):
    function = next(iter(get_radio_profile(profile).usb_identity.audio_codec))
    return function.vid, function.pid


def _paired(profile, cards, listing):
    identity = get_radio_profile(profile).usb_identity if profile else None
    enumeration = PortAudioEnumeration(
        (HostApiRecord(0, "ALSA", len(listing), 5, 5),), _records(listing), 0, True
    )
    return pair(adapt_linux(_raw(identity, cards), enumeration), PORT, identity)


def test_a_codec_with_both_directions_wins_over_a_one_direction_device():
    """Synthetic FTX-1 beside a webcam; not hardware-verified."""
    result = _paired(
        "FTX-1",
        [_codec("FTX-1", "USB Audio Device", BOTH), WEBCAM_CARD],
        (
            ("capture+render", True, 5, "USB Audio Device: - (hw:1,0)"),
            ("capture", True, 3, "USB Video Device: - (hw:2,0)"),
        ),
    )
    assert isinstance(result, PairOk), result
    assert (result.rx_index, result.tx_index) == (5, 5)


def test_two_one_direction_codecs_are_ambiguous():
    """Synthetic codec listed twice, receive only; not hardware-verified."""
    vid, pid = _declared("FTX-1")
    result = _paired(
        "FTX-1",
        [
            ("one", vid, pid, "USB Audio Device", CAPTURE_ONLY),
            ("two", vid, pid, "USB Audio Device", CAPTURE_ONLY),
        ],
        (
            ("capture", True, 5, "USB Audio Device: - (hw:1,0)"),
            ("capture", True, 6, "USB Audio Device: - (hw:2,0)"),
        ),
    )
    assert isinstance(result, PairRefused), result
    assert result.reason == "codec_ambiguous"


# (what the card declares, what PortAudio lists, the refusal or None)
SERIAL_AMBIGUOUS = [
    (BOTH, "capture", "serial_ambiguous"),
    (BOTH, "capture+render", None),
]


@pytest.mark.parametrize("declares,listed,refused", SERIAL_AMBIGUOUS)
def test_an_ambiguous_serial_port_takes_no_one_direction_codec(
    declares, listed, refused
):
    """Synthetic second serial device and no profile; not hardware-verified."""
    raw = _raw(None, [("codec", "1234", "5678", "USB Audio CODEC", declares)])
    usb, ports, sound = (
        list(raw.usb_devices),
        list(raw.serial_devices),
        list(raw.audio_devices),
    )
    usb.append(
        {
            "path": "serial2",
            "parent": "hub",
            "devpath": "9",
            "is_hub": False,
            "vendor_id": "0403",
            "product_id": "6001",
        }
    )
    ports.append(
        {"device": "/dev/ttyUSB1", "usb_device": "serial2", "path": "serial2:1.0"}
    )
    listing = ((listed, True, 3, "USB Audio CODEC: - (hw:1,0)"),) + L2[1:]
    enumeration = PortAudioEnumeration(
        (HostApiRecord(0, "ALSA", len(listing), 5, 5),),
        _records(listing),
        0,
        True,
    )
    snapshot = adapt_linux(
        RawLinux(tuple(usb), tuple(ports), tuple(sound), None, ()), enumeration
    )
    result = pair(snapshot, PORT, None)
    if refused is None:
        # A codec listing both directions is proven on its own (MOR-5708).
        assert isinstance(result, PairOk), result
        assert (result.rx_index, result.tx_index) == (3, 3)
    else:
        # The one-direction codec proves nothing while the port is
        # ambiguous: the refusal made before stands.
        assert isinstance(result, PairRefused), result
        assert result.reason == refused


# --- 8. Over the real audio WebSocket ---------------------------------------


async def test_web_socket_tells_a_refused_transmit_and_keeps_receive(
    monkeypatch, caplog
):
    """Real server, radio and driver on synthetic Linux lists; not hardware-verified."""
    import json

    from test_icom7610_serial_radio import _FakeSerialCivLink
    from test_web_server import (
        _close_ws,
        _ws_connect,
        _ws_recv_frame,
        _ws_send_text,
    )

    from rigplane.backends.ic705 import Ic705SerialRadio
    from rigplane.core.types import AudioCodec
    from rigplane.web.protocol import (
        AUDIO_CODEC_PCM16,
        AUDIO_HEADER_SIZE,
        MSG_TYPE_AUDIO_RX,
    )
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.ws import WS_OP_BINARY, WS_OP_TEXT

    vid, pid = _declared("IC-705")
    backend = _linux_topology(
        monkeypatch,
        IC705_LISTING,
        "IC-705",
        [("codec", vid, pid, "USB Audio Device", CAPTURE_ONLY)],
    )
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda: backend)
    # The enumeration is the synthetic one above, whoever asks for it.
    monkeypatch.setattr(
        usb_driver, "_extract_sounddevice_module", lambda _backend: None
    )
    radio = Ic705SerialRadio(
        device=PORT,
        profile=get_radio_profile("IC-705"),
        audio_codec=AudioCodec.PCM_1CH_16BIT,
        civ_link=_FakeSerialCivLink(model_id=0xA4),
        _enumerate_serial_ports_fn=lambda: [],
    )
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    writer = None
    try:
        await radio.connect()
        server._server = await asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")

        async def receive():
            async with asyncio.timeout(5):
                return await _ws_recv_frame(reader)

        async def text_of(kind):
            while True:
                opcode, payload = await receive()
                if opcode == WS_OP_TEXT:
                    message = json.loads(payload)
                    if message["type"] == kind:
                        return message

        async def rx_block():
            while True:
                opcode, payload = await receive()
                if opcode == WS_OP_BINARY:
                    return payload

        await _ws_send_text(
            writer,
            json.dumps(
                {
                    "type": "audio_start",
                    "direction": "rx",
                    "preferred_rx_codec": "pcm16",
                }
            ),
        )
        await text_of("audio_format")
        assert len(backend.rx_streams) == 1 and backend.rx_streams[0].running
        pcm = b"\x01\x00" * 960
        backend.rx_streams[0].inject_frame(pcm)
        first = await rx_block()
        assert first[:2] == bytes([MSG_TYPE_AUDIO_RX, AUDIO_CODEC_PCM16])
        assert first[AUDIO_HEADER_SIZE:] == pcm

        # The radio lists no playback device: transmit is refused, and the
        # refusal reaches this client on the socket it is receiving on.
        await _ws_send_text(
            writer, json.dumps({"type": "audio_start", "direction": "tx"})
        )
        assert await text_of("error") == {
            "type": "error",
            "message": "audio_start: TX audio failed to start: other",
            "reason": "no_tx_device",
        }
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.name == "rigplane.web.handlers.audio"
            and record.levelno == logging.WARNING
        ]
        assert warnings == [
            "audio: TX start refused — the radio's transmit audio device was "
            "not found (reason=no_tx_device)"
        ]
        assert not (backend.tx_streams or backend.duplex_streams)
        assert radio.audio_session.tx_demand == 0

        # The socket stays open and receive goes on.
        assert not writer.is_closing()
        backend.rx_streams[0].inject_frame(pcm)
        second = await rx_block()
        assert second[AUDIO_HEADER_SIZE:] == pcm
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await radio.disconnect()


# --- 9. The public resolver refuses a codec that lists one direction --------


def test_public_resolver_refuses_a_codec_listing_one_direction(monkeypatch):
    """Synthetic IC-705 card, receive only; not hardware-verified."""
    from dataclasses import asdict

    from rigplane.audio import _usb_raw_linux, _usb_resolve
    from rigplane.audio._usb_pairing import WindowsAudioTopologyError
    from rigplane.usb_audio_resolve import resolve_audio_for_serial_port

    vid, pid = _declared("IC-705")
    identity = get_radio_profile("IC-705").usb_identity
    raw = _raw(identity, [("codec", vid, pid, "USB Audio Device", CAPTURE_ONLY)])
    records = [asdict(record) for record in _records(IC705_LISTING)]
    sd = SimpleNamespace(
        query_devices=lambda: records,
        query_hostapis=lambda: [
            {
                "name": "ALSA",
                "devices": list(range(len(records))),
                "default_input_device": 5,
                "default_output_device": 5,
            }
        ],
    )
    # The resolver reads the tree itself; it is not the driver's reader.
    monkeypatch.setattr(_usb_resolve.platform, "system", lambda: "Linux")
    monkeypatch.setattr(_usb_raw_linux, "read_raw_linux", lambda **_: raw)
    with pytest.raises(WindowsAudioTopologyError) as raised:
        resolve_audio_for_serial_port(
            PORT, sounddevice_module=sd, usb_identity=identity
        )
    assert raised.value.reason == "endpoint_names"
    assert raised.value.refusal.wire_reason == "usb_topology_unavailable"
    assert raised.value.refusal.pairing_check == "no_unique_same_host_api_pair"


# --- 10. A saved device serves only the direction it supports (MOR-6241 round 4)
#
# Windows-like separate endpoints: capture-only index 7, playback-only
# index 8. Saving one direction must not lend its device to the other.

CAPTURE_ONLY_7 = _info(7, "USB Audio CODEC", 2, 0)
PLAYBACK_ONLY_8 = _info(8, "USB Audio CODEC", 0, 2)


def test_saved_capture_only_never_serves_transmit():
    """Synthetic separate endpoints; not hardware-verified."""
    selection = _select_usb_audio_devices(
        [_usb(CAPTURE_ONLY_7), _usb(PLAYBACK_ONLY_8)],
        rx_device="7",
        tx_device=None,
    )
    assert selection.device("rx").index == 7
    assert selection.device("tx").index == 8


def test_saved_playback_only_never_serves_receive():
    """Synthetic separate endpoints; not hardware-verified."""
    selection = _select_usb_audio_devices(
        [_usb(CAPTURE_ONLY_7), _usb(PLAYBACK_ONLY_8)],
        rx_device=None,
        tx_device="8",
    )
    assert selection.device("rx").index == 7
    assert selection.device("tx").index == 8


def test_device_with_both_directions_saved_for_one_serves_both():
    """Synthetic duplex device; not hardware-verified."""
    duplex = _usb(_info(7, "USB Audio CODEC", 2, 2))
    other = _usb(_info(8, "Other", 2, 0))
    selection = _select_usb_audio_devices(
        [duplex, other], rx_device="7", tx_device=None
    )
    assert (selection.device("rx").index, selection.device("tx").index) == (7, 7)


# --- 11. The Windows name fallback needs both directions named (round 4) ------


async def test_windows_name_fallback_lone_playback_refuses_both_directions(
    monkeypatch,
):
    """Synthetic lone playback with no Windows device tree; not hardware-verified."""
    backend = _windows_names(monkeypatch, [PLAYBACK])
    driver = UsbAudioDriver(backend=backend, serial_port="COM3")
    try:
        with pytest.raises(AudioTopologyUnavailableError) as raised_tx:
            await driver.start_tx()
        assert classify_audio_start_failure(raised_tx.value).reason == (
            "usb_topology_unavailable"
        )
        with pytest.raises(AudioTopologyUnavailableError):
            await driver.start_rx(lambda _frame: None)
        assert driver.selected_rx_device is None
        assert driver.selected_tx_device is None
    finally:
        await driver.stop_tx()
        await driver.stop_rx()


# --- 12. A headset card on the radio's hub forbids the one-way guess (round 4)


def test_unlisted_headset_card_with_both_directions_makes_choice_ambiguous():
    """Synthetic IC-7610 (no declared codec VID:PID) with a headset card the
    OS says has both directions while PortAudio lists nothing for it; not
    hardware-verified."""
    result = _paired(
        "IC-7610",
        [
            ("codec", "1234", "5678", "USB Audio CODEC", BOTH),
            ("headset", "046D", "0825", "USB Headset", ("pcmC2D0c", "pcmC2D0p")),
        ],
        (("capture", True, 3, "USB Audio CODEC: - (hw:1,0)"),) + L2[1:],
    )
    assert isinstance(result, PairRefused), result
    assert result.reason == "codec_ambiguous"


def test_declared_vid_pid_survives_an_unlisted_headset_card():
    """Synthetic FTX-1 (declared codec VID:PID) with the same unlisted
    headset card: the declared identity stays sufficient; not
    hardware-verified."""
    vid, pid = _declared("FTX-1")
    result = _paired(
        "FTX-1",
        [
            ("codec", vid, pid, "USB Audio Device", BOTH),
            ("headset", "046D", "0825", "USB Headset", ("pcmC2D0c", "pcmC2D0p")),
        ],
        (
            ("capture", True, 5, "USB Audio Device: - (hw:1,0)"),
            ("capture+render", False, 0, "HDA Intel PCH: Analog (hw:0,0)"),
        ),
    )
    assert isinstance(result, PairOk), result
    assert (result.rx_index, result.tx_index) == (5, None)


# --- 13. A push-time TX refusal ends the transmission on the socket (round 4) -


def _ws_send_binary(writer, payload: bytes) -> None:
    """Send a masked binary frame (client→server)."""
    import struct

    mask = b"\xde\xad\xbe\xef"
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    length = len(payload)
    if length <= 125:
        header = bytes([0x82, 0x80 | length]) + mask
    elif length <= 65535:
        header = struct.pack("!BBH", 0x82, 0x80 | 126, length) + mask
    else:
        header = struct.pack("!BBQ", 0x82, 0x80 | 127, length) + mask
    writer.write(header + masked)


async def test_web_socket_tx_push_refusal_ends_transmission(monkeypatch):
    """Real server and socket, session-path radio double whose TX arm raises
    the typed tx-only refusal; not hardware-verified."""
    import asyncio as _asyncio
    import json

    from test_managed_tx_web_projection import _GatePort, _gate_authority
    from test_web_audio_tx_session import _SessionLanRadio
    from test_web_server import (
        _close_ws,
        _ws_connect,
        _ws_recv_frame,
        _ws_send_text,
    )

    from rigplane.audio.usb_driver import AudioDeviceSelectionError
    from rigplane.web.protocol import (
        AUDIO_CODEC_PCM16,
        AUDIO_HEADER_SIZE,
        MSG_TYPE_AUDIO_TX,
    )
    from rigplane.web.server import WebConfig, WebServer
    from rigplane.ws import WS_OP_TEXT

    class _NoPlaybackRadio(_SessionLanRadio):
        tx_missing = True

        async def start_tx(self) -> None:
            if self.tx_missing:
                raise AudioDeviceSelectionError(
                    "No suitable TX USB audio device was found.",
                    detail_reason="no_tx_device",
                    missing_direction="tx",
                )
            await super().start_tx()

    radio = _NoPlaybackRadio()
    server = WebServer(radio, WebConfig(host="127.0.0.1", port=0))
    managed = _gate_authority()
    server._production_managed_tx_port = _GatePort(managed)  # type: ignore[assignment]
    writer = None
    try:
        server._server = await _asyncio.start_server(
            server._accept_client, "127.0.0.1", 0
        )
        reader, writer, _ = await _ws_connect("127.0.0.1", server.port, "/api/v1/audio")
        # The managed key is what opens the web TX gate (MOR-2870): without
        # it the frame never reaches the push it must test.
        await managed.ptt_down("web")

        async def text_of(kind, timeout=5.0):
            while True:
                opcode, payload = await _ws_recv_frame(reader, timeout=timeout)
                if opcode == WS_OP_TEXT:
                    message = json.loads(payload)
                    if message["type"] == kind:
                        return message

        async def no_frame(timeout=0.5):
            try:
                await _ws_recv_frame(reader, timeout=timeout)
            except TimeoutError:
                return True
            return False

        def mic_frame():
            return (
                bytes([MSG_TYPE_AUDIO_TX, AUDIO_CODEC_PCM16])
                + b"\x00" * (AUDIO_HEADER_SIZE - 2)
                + b"\x01\x00" * 480
            )

        # Receive stays off: transmit starts on the lease alone.
        await _ws_send_text(
            writer, json.dumps({"type": "audio_start", "direction": "tx"})
        )
        assert (await text_of("audio_tx_format"))["type"] == "audio_tx_format"
        assert radio.audio_session.tx_demand == 1

        # The first microphone frame names the missing playback device once.
        _ws_send_binary(writer, mic_frame())
        assert await text_of("error") == {
            "type": "error",
            "message": "audio_start: TX audio failed to start: other",
            "reason": "no_tx_device",
        }
        assert radio.audio_session.tx_demand == 0
        assert not writer.is_closing()

        # Further frames do not repeat it: the transmission is over.
        _ws_send_binary(writer, mic_frame())
        assert await no_frame()

        # The next start works when the device is back.
        radio.tx_missing = False
        await _ws_send_text(
            writer, json.dumps({"type": "audio_start", "direction": "tx"})
        )
        assert (await text_of("audio_tx_format"))["type"] == "audio_tx_format"
        _ws_send_binary(writer, mic_frame())
        assert await no_frame()
        assert radio.audio_session.tx_demand == 1
        assert radio.pushed == [b"\x01\x00" * 480]
    finally:
        try:
            if writer is not None:
                await _close_ws(writer)
        finally:
            try:
                await server.stop()
            finally:
                await managed.ptt_up("web")
                await managed.close()


# --- 14. The digital-mode bridge degrades to RX-only without TX (round 4) -----


async def test_bridge_missing_playback_goes_rx_only_while_browser_receives(
    monkeypatch,
):
    """Session-path radio double whose TX arm raises the typed tx-only
    refusal while the browser already receives; not hardware-verified."""
    from test_audio_bridge import _split_cable_backend

    from rigplane.audio.bridge import AudioBridge
    from rigplane.audio.session import AudioSession
    from rigplane.audio.usb_driver import AudioDeviceSelectionError
    from rigplane.audio_bus import AudioBus
    from rigplane.core.types import AudioCodec

    class _TxRefusedRadio:
        audio_codec = AudioCodec.PCM_1CH_16BIT
        audio_tx_codec = AudioCodec.PCM_1CH_16BIT
        audio_sample_rate = 16_000
        connected = True

        def __init__(self) -> None:
            self._audio_bus = AudioBus(self)
            self._audio_session = AudioSession(self)
            self.callback = None

        @property
        def audio_bus(self):
            return self._audio_bus

        @property
        def audio_session(self):
            return self._audio_session

        async def start_rx(self, callback):
            self.callback = callback

        async def stop_rx(self):
            self.callback = None

        async def start_tx(self):
            raise AudioDeviceSelectionError(
                "No suitable TX USB audio device was found.",
                detail_reason="no_tx_device",
                missing_direction="tx",
            )

        async def stop_tx(self):
            pass

    radio = _TxRefusedRadio()
    browser_rx = await radio.audio_session.subscribe_rx("web-audio")
    bridge = AudioBridge(radio, backend=_split_cable_backend())
    await bridge.start()
    try:
        assert bridge.direction == "RX only"
        assert radio.callback is not None
        assert radio.audio_session.rx_demand == 2
        assert radio.audio_session.tx_demand == 0
    finally:
        await bridge.stop()
        await browser_rx.release()
