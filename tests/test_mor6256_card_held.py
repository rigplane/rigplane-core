"""A held Linux sound card is "in use", not "not found" (MOR-6256).

Fake sysfs/proc trees and PortAudio lists behind the real reader, pairing
and driver, for two radios with different MOR-6241 proofs (the FTX-1's
declared VID:PID, the IC-7610's own two card directions); not
hardware-verified.
"""

import functools

import pytest

from rigplane.audio import _usb_raw_linux, usb_driver
from rigplane.audio._portaudio_enum import (
    HostApiRecord,
    PortAudioDeviceRecord,
    PortAudioEnumeration,
)
from rigplane.audio._usb_pairing import WindowsAudioTopologyError
from rigplane.audio._usb_raw_linux import RawLinux
from rigplane.audio.backend import (
    AudioDeviceBusyError,
    AudioDeviceId,
    AudioDeviceInfo,
    FakeAudioBackend,
)
from rigplane.audio.usb_driver import (
    AudioDeviceSelectionError,
    UsbAudioDriver,
    classify_audio_start_failure,
)
from rigplane.profiles import get_radio_profile
from rigplane.web.handlers.audio import TX_DEVICE_REFUSAL_PREFIX, tx_device_refusal

PORT = "/dev/ttyUSB0"
HUB = "/sys/bus/usb/devices/1-1"
# The real held-check, bound to the fake roots per test (like read_raw_linux's
# sysfs_root=); captured before any monkeypatching.
_REAL_HELD = _usb_raw_linux.alsa_direction_held
CODEC = "/sys/bus/usb/devices/1-2"
CODECS = {"FTX-1": ("0D8C", "0016"), "IC-7610": ("1234", "5678")}
BOTH = ("pcmC1D0c", "pcmC1D0p")
HELD = "state: RUNNING\nowner_pid: 0\n"
CLOSED = "closed\n"
PCH = ("capture+render", 0, "HDA Intel PCH: Analog (hw:0,0)")
CAPTURE_3 = ("capture", 3, "USB Audio CODEC (hw:1,0)")
RENDER_3 = ("render", 3, "USB Audio CODEC (hw:1,0)")


@pytest.fixture(autouse=True)
def _no_coreaudio_lookup(monkeypatch):
    monkeypatch.setattr(usb_driver, "_get_uid_map", lambda: {})


def _info(index, name, inputs, outputs):
    return AudioDeviceInfo(
        id=AudioDeviceId(index),
        name=name,
        input_channels=inputs,
        output_channels=outputs,
    )


def _tree(tmp_path, owners, target_of=lambda owner: owner + ":1.0"):
    """Fake sysfs/proc roots; each card<N>'s device link resolves to its row path."""
    sysroot, procroot = tmp_path / "sys", tmp_path / "proc"
    for number, owner in enumerate(owners, start=1):
        node = sysroot / target_of(owner).removeprefix("/sys/")
        node.mkdir(parents=True)
        link = sysroot / "class/sound" / f"card{number}"
        link.mkdir(parents=True)
        (link / "device").symlink_to(node)
    (procroot / "self/task").mkdir(parents=True)
    return sysroot, procroot


def _hold(procroot, card, suffix, text):
    directory = procroot / "asound" / f"card{card}" / f"pcm0{suffix}" / "sub0"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "status").write_text(text)


def _raw(cards):
    """One radio hub: its serial device and each (owner, vid, pid, name, pcm) card."""
    usb = [
        {
            "path": "/sys/bus/usb/devices/usb1",
            "parent": None,
            "devpath": "0",
            "is_hub": True,
            "vendor_id": "1D6B",
            "product_id": "0002",
        },
        {
            "path": HUB,
            "parent": "/sys/bus/usb/devices/usb1",
            "devpath": "1",
            "is_hub": True,
            "vendor_id": "1D6B",
            "product_id": "0003",
        },
        {
            "path": HUB + ".1",
            "parent": HUB,
            "devpath": "1.1",
            "is_hub": False,
            "vendor_id": "10C4",
            "product_id": "EA60",
        },
    ]
    sound = []
    for number, (owner, vid, pid, name, pcm) in enumerate(cards, start=1):
        usb.append(
            {
                "path": owner,
                "parent": HUB,
                "devpath": f"1.{number + 1}",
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
                "id": "CODEC",
                "name": name,
                "pcm": list(pcm),
            }
        )
    return RawLinux(
        tuple(usb),
        ({"device": PORT, "usb_device": HUB + ".1", "path": HUB + ".1:1.0"},),
        tuple(sound),
        None,
        (),
    )


def _enumeration(listing):
    return PortAudioEnumeration(
        (HostApiRecord(0, "ALSA", len(listing), 5, 5),),
        tuple(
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
            for direction, index, name in listing
        ),
        0,
        True,
    )


def _driver(monkeypatch, tmp_path, profile, cards, listing, **kwargs):
    """The real driver on the fake trees; the listing box is re-read per start."""
    target_of = kwargs.pop("target_of", lambda owner: owner + ":1.0")
    sysroot, procroot = _tree(tmp_path, [card[0] for card in cards], target_of)
    monkeypatch.setattr(usb_driver.platform, "system", lambda: "Linux")
    monkeypatch.setattr(_usb_raw_linux, "read_raw_linux", lambda **_: _raw(cards))
    monkeypatch.setattr(
        _usb_raw_linux,
        "alsa_direction_held",
        functools.partial(_REAL_HELD, sysfs_root=str(sysroot), proc_root=str(procroot)),
    )
    box = {"listing": listing}
    monkeypatch.setattr(
        usb_driver,
        "_read_portaudio_enumeration",
        lambda _: _enumeration(box["listing"]),
    )
    backend = FakeAudioBackend(
        [
            _info(index, name, 2 if "capture" in d else 0, 2 if "render" in d else 0)
            for d, index, name in box["listing"]
        ]
    )
    driver = UsbAudioDriver(
        backend=backend,
        serial_port=PORT,
        usb_identity=get_radio_profile(profile).usb_identity,
        **kwargs,
    )
    return driver, backend, procroot, box


def _card(profile, pcm, owner=CODEC):
    return (owner, *CODECS[profile], "USB Audio CODEC", pcm)


# --- The held card refuses as in-use, per direction ---------------------------


@pytest.mark.parametrize("profile,pcm", [("FTX-1", ()), ("IC-7610", BOTH)])
async def test_held_card_refuses_receive_as_in_use(monkeypatch, tmp_path, profile, pcm):
    """Both directions held, no saved device: the no_codec refusal becomes
    device_in_use / card_held_not_listed. Fails on main (plain no_codec)."""
    driver, backend, _, _ = _driver(
        monkeypatch, tmp_path, profile, [_card(profile, pcm)], [PCH]
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    _hold(tmp_path / "proc", 1, "p", HELD)
    with pytest.raises(AudioDeviceBusyError) as raised:
        await driver.start_rx(lambda _frame: None)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail.missing_direction == "rx"
    assert detail.holder is None and detail.busy is None
    cause = raised.value.__cause__
    assert isinstance(cause, WindowsAudioTopologyError)
    assert cause.refusal.reason == "no_codec"
    with pytest.raises(AudioDeviceBusyError) as raised_tx:
        await driver.start_tx()
    assert classify_audio_start_failure(raised_tx.value).missing_direction == "tx"
    assert not (backend.rx_streams or backend.tx_streams)


@pytest.mark.parametrize(
    "selector",
    ["ALSA|" + CODEC + ":pcm0", "ALSA|name:USB Audio CODEC (hw:1,0)"],
    ids=["stable-id", "card-name"],
)
async def test_saved_device_meaning_the_held_card_refuses_as_in_use(
    monkeypatch, tmp_path, selector
):
    """A saved selector for this very card: override_not_found becomes
    device_in_use / card_held_not_listed. Fails on main."""
    driver, _, _, _ = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        rx_device=selector,
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    with pytest.raises(AudioDeviceBusyError) as raised:
        await driver.start_rx(lambda _frame: None)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail.missing_direction == "rx"
    assert isinstance(raised.value.__cause__, AudioDeviceSelectionError)
    assert raised.value.__cause__.detail_reason == "override_not_found"


async def test_saved_device_that_is_another_card_keeps_todays_refusal(
    monkeypatch, tmp_path
):
    """Guard: the saved selector names another card, so override_not_found
    stays (unchanged behaviour, passes on main)."""
    driver, _, _, _ = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        rx_device="ALSA|/sys/bus/pci0000:00/audio:pcm0",
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    with pytest.raises(AudioDeviceSelectionError) as raised:
        await driver.start_rx(lambda _frame: None)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == ("other", "override_not_found")


async def test_saved_device_for_one_direction_both_held_refuses_both_as_in_use(
    monkeypatch, tmp_path
):
    """A saved device for receive only, both directions held: receive AND
    transmit are refused as held, each with its own missing_direction (the
    transmit side shares receive's refusal and is judged by its own
    direction of the card). Fails on main (plain override_not_found)."""
    driver, _, _, _ = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        rx_device="ALSA|" + CODEC + ":pcm0",
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    _hold(tmp_path / "proc", 1, "p", HELD)
    with pytest.raises(AudioDeviceBusyError) as raised_rx:
        await driver.start_rx(lambda _frame: None)
    detail_rx = classify_audio_start_failure(raised_rx.value)
    assert (detail_rx.reason, detail_rx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail_rx.missing_direction == "rx"
    with pytest.raises(AudioDeviceBusyError) as raised_tx:
        await driver.start_tx()
    detail_tx = classify_audio_start_failure(raised_tx.value)
    assert (detail_tx.reason, detail_tx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail_tx.missing_direction == "tx"


@pytest.mark.parametrize(
    "held,listed,starts,refused,missing",
    [("p", CAPTURE_3, "rx", "tx", "tx"), ("c", RENDER_3, "tx", "rx", "rx")],
    ids=["playback-held", "capture-held"],
)
async def test_one_direction_held_judged_by_itself(
    monkeypatch, tmp_path, held, listed, starts, refused, missing
):
    """A one-direction codec whose missing side is held: the other direction
    starts, the held one is device_in_use with its missing_direction (the
    MOR-6241 consumers still see "tx" for a held playback). Fails on main."""
    driver, backend, _, _ = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [listed, PCH]
    )
    _hold(tmp_path / "proc", 1, held, HELD)
    if starts == "rx":
        await driver.start_rx(lambda _frame: None)
    else:
        await driver.start_tx()
    with pytest.raises(AudioDeviceBusyError) as raised:
        if refused == "tx":
            await driver.start_tx()
        else:
            await driver.start_rx(lambda _frame: None)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail.missing_direction == missing
    if missing == "tx":
        assert tx_device_refusal(raised.value) == {
            "type": "error",
            "message": TX_DEVICE_REFUSAL_PREFIX + "device_in_use",
            "reason": "card_held_not_listed",
        }
    assert len(backend.rx_streams if starts == "rx" else backend.tx_streams) == 1
    await driver.stop_tx()
    await driver.stop_rx()


async def test_capture_held_only_leaves_transmit_with_todays_refusal(
    monkeypatch, tmp_path
):
    """The no_codec card with only capture held: receive is in-use, transmit
    keeps the plain no_codec. Fails on main for the receive half."""
    driver, _, _, _ = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [PCH]
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    with pytest.raises(AudioDeviceBusyError):
        await driver.start_rx(lambda _frame: None)
    with pytest.raises(WindowsAudioTopologyError) as raised:
        await driver.start_tx()
    assert raised.value.refusal.reason == "no_codec"


async def test_unlisted_card_capture_closed_playback_held_refuses_tx_as_in_use(
    monkeypatch, tmp_path
):
    """The unlisted card with capture closed and playback held: a transmit
    start is device_in_use / card_held_not_listed with missing_direction
    "tx"; a receive start keeps the plain no_codec from its side. Fails
    before the raise-condition fix (the raise of the shared refusal drops
    the replaced transmit side)."""
    driver, _, procroot, _ = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [PCH]
    )
    _hold(procroot, 1, "c", CLOSED)
    _hold(procroot, 1, "p", HELD)
    with pytest.raises(AudioDeviceBusyError) as raised_tx:
        await driver.start_tx()
    detail_tx = classify_audio_start_failure(raised_tx.value)
    assert (detail_tx.reason, detail_tx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail_tx.missing_direction == "tx"
    with pytest.raises(WindowsAudioTopologyError) as raised_rx:
        await driver.start_rx(lambda _frame: None)
    assert raised_rx.value.refusal.reason == "no_codec"


# --- Free, unknown or unproven: today's refusal, byte for byte ----------------


@pytest.mark.parametrize("case", ["closed", "missing", "own-thread", "stale"])
async def test_a_free_or_unknown_card_keeps_todays_refusal(monkeypatch, tmp_path, case):
    """Guards for unchanged behaviour (pass on main): the card is free, its
    status is missing, the holder is one of our own threads, or the cached
    card number now belongs to another device."""
    target_of = (
        (lambda owner: "/sys/bus/usb/devices/9-9:1.0")
        if case == "stale"
        else (lambda owner: owner + ":1.0")
    )
    driver, _, procroot, _ = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        target_of=target_of,
    )
    if case == "closed":
        _hold(procroot, 1, "c", CLOSED)
    elif case == "own-thread":
        _hold(procroot, 1, "c", "state: RUNNING\nowner_pid: 4242\n")
        (procroot / "self/task/4242").mkdir()
    with pytest.raises(WindowsAudioTopologyError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert raised.value.refusal.reason == "no_codec"


async def test_two_possible_cards_give_no_verdict(monkeypatch, tmp_path):
    """Guard (passes on main): two proven cards under the hub, both unlisted
    and both held — no single card to name, today's no_codec."""
    driver, _, procroot, _ = _driver(
        monkeypatch,
        tmp_path,
        "FTX-1",
        [_card("FTX-1", ()), _card("FTX-1", BOTH, owner="/sys/bus/usb/devices/1-3")],
        [PCH],
    )
    _hold(procroot, 1, "c", HELD)
    _hold(procroot, 2, "c", HELD)
    with pytest.raises(WindowsAudioTopologyError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert raised.value.refusal.reason == "no_codec"


# --- Held, then released: the next start re-scans and succeeds -----------------


async def test_released_card_restarts_after_a_device_rescan(monkeypatch, tmp_path):
    """The busy error is re-raised without a re-scan while the card is held;
    once it reads closed the ordinary refusal returns, the re-scan runs and
    the retry starts. Fails on main (the first start is no_codec, so the
    re-scan would already run there)."""
    driver, backend, procroot, box = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [PCH]
    )
    _hold(procroot, 1, "c", HELD)
    with pytest.raises(AudioDeviceBusyError):
        await driver.start_rx(lambda _frame: None)
    assert not backend.rx_streams

    def refresh():
        box["listing"] = [("capture+render", 3, "USB Audio CODEC (hw:1,0)"), PCH]
        backend.add_device(_info(3, "USB Audio CODEC (hw:1,0)", 2, 2))
        return True

    monkeypatch.setattr(backend, "refresh_devices", refresh, raising=False)
    _hold(procroot, 1, "c", CLOSED)
    await driver.start_rx(lambda _frame: None)
    assert len(backend.rx_streams) == 1
    assert driver.selected_rx_device.index == 3
    await driver.stop_rx()


# --- The bridge keeps the MOR-6241 RX-only degradation -------------------------


async def test_bridge_held_playback_goes_rx_only(monkeypatch):
    """A busy error with missing_direction "tx" keeps the bridge's receive
    running without transmit. Fails on main (busy errors carried no
    missing_direction, so the bridge re-raised)."""
    from test_audio_bridge import _split_cable_backend

    from rigplane.audio.bridge import AudioBridge
    from rigplane.audio.session import AudioSession
    from rigplane.audio_bus import AudioBus
    from rigplane.core.types import AudioCodec

    class _HeldCardRadio:
        audio_codec = AudioCodec.PCM_1CH_16BIT
        audio_tx_codec = AudioCodec.PCM_1CH_16BIT
        audio_sample_rate = 16_000
        connected = True

        def __init__(self) -> None:
            self._audio_bus = AudioBus(self)
            self._audio_session = AudioSession(self)
            self.callback = None

        audio_bus = property(lambda self: self._audio_bus)
        audio_session = property(lambda self: self._audio_session)

        async def start_rx(self, callback):
            self.callback = callback

        async def stop_rx(self):
            self.callback = None

        async def start_tx(self):
            raise AudioDeviceBusyError(
                "The radio's sound card is in use and was not listed.",
                detail_reason="card_held_not_listed",
                missing_direction="tx",
            )

        async def stop_tx(self):
            pass

    radio = _HeldCardRadio()
    browser_rx = await radio.audio_session.subscribe_rx("web-audio")
    bridge = AudioBridge(radio, backend=_split_cable_backend())
    await bridge.start()
    try:
        assert bridge.direction == "RX only"
        assert radio.callback is not None
        assert radio.audio_session.tx_demand == 0
    finally:
        await bridge.stop()
        await browser_rx.release()
