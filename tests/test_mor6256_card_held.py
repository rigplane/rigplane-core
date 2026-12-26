"""A held Linux sound card is "in use", not "not found" (MOR-6256).

Fake sysfs/proc trees and PortAudio lists behind the real reader, pairing
and driver, for two radios with different MOR-6241 proofs (the FTX-1's
declared VID:PID, the IC-7610's own two card directions); not
hardware-verified. The held-card refusal only changes the REASON of the
refusal it replaces: the re-scan, retry, lease and release behaviour is
the one origin/main has for that refusal.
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
    RefreshingFakeAudioBackend,
)
from rigplane.audio.usb_driver import (
    AudioDeviceHeldCardError,
    AudioDeviceSelectionError,
    UsbAudioDriver,
    classify_audio_start_failure,
)
from rigplane.profiles import get_radio_profile
from rigplane.testing.timing import virtual_clock
from rigplane.web.handlers.audio import TX_DEVICE_REFUSAL_PREFIX, tx_device_refusal

PORT = "/dev/ttyUSB0"
HUB = "/sys/bus/usb/devices/1-1"
# The real held-check, bound to the fake roots per test (like read_raw_linux's
# sysfs_root=); captured before any monkeypatching.
_REAL_HELD = _usb_raw_linux.alsa_direction_held
CODEC = "/sys/bus/usb/devices/1-2"
CODECS = {"FTX-1": ("0D8C", "0016"), "IC-7610": ("1234", "5678")}
BOTH = ("pcmC1D0c", "pcmC1D0p")
# The kernel's real status format: spaces before the colons.
HELD = "state: RUNNING\nowner_pid   : 0\ntrigger_time: 1234.567890\n"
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
    (procroot / "self/fd").mkdir(parents=True)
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
    refreshing = kwargs.pop("refreshing", False)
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
    backend = (RefreshingFakeAudioBackend if refreshing else FakeAudioBackend)(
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


# --- The held card refuses as in-use; only the reason changes ------------------


@pytest.mark.parametrize("profile,pcm", [("FTX-1", ()), ("IC-7610", BOTH)])
async def test_held_card_refuses_receive_as_in_use(monkeypatch, tmp_path, profile, pcm):
    """Both directions held, no saved device: the no_codec refusal becomes
    device_in_use / card_held_not_listed. missing_direction stays None —
    copied from the no_codec refusal, which has none (changed from the
    third pass, which invented one). Fails on the old head (a busy error
    with an invented direction)."""
    driver, backend, _, _ = _driver(
        monkeypatch, tmp_path, profile, [_card(profile, pcm)], [PCH]
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    _hold(tmp_path / "proc", 1, "p", HELD)
    with pytest.raises(AudioDeviceHeldCardError) as raised:
        await driver.start_rx(lambda _frame: None)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail.missing_direction is None
    assert detail.holder is None and detail.busy is None
    cause = raised.value.__cause__
    assert isinstance(cause, WindowsAudioTopologyError)
    assert cause.refusal.reason == "no_codec"
    with pytest.raises(AudioDeviceHeldCardError) as raised_tx:
        await driver.start_tx()
    detail_tx = classify_audio_start_failure(raised_tx.value)
    assert (detail_tx.reason, detail_tx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail_tx.missing_direction is None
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
    device_in_use / card_held_not_listed, keeping the refusal's own
    missing_direction. Fails on the old head (busy error type)."""
    driver, _, _, _ = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        rx_device=selector,
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    with pytest.raises(AudioDeviceHeldCardError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert not isinstance(raised.value, AudioDeviceBusyError)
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


async def test_saved_external_card_gone_and_radio_card_held_keeps_todays_refusal(
    monkeypatch, tmp_path
):
    """A saved RECEIVE device that is another card and is gone, no saved
    transmit device, the radio's card held: BOTH directions keep today's
    refusal — the transmit side, which shares receive's override_not_found,
    is judged with receive's selector, so a stranger's gone card never
    turns into "the radio's card is held". Fails on the old head (the
    transmit side was judged without a selector and became busy)."""
    driver, _, procroot, _ = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        rx_device="ALSA|/sys/bus/pci0000:00/audio:pcm0",
    )
    _hold(procroot, 1, "c", HELD)
    _hold(procroot, 1, "p", HELD)
    with pytest.raises(AudioDeviceSelectionError) as raised_rx:
        await driver.start_rx(lambda _frame: None)
    assert not isinstance(raised_rx.value, AudioDeviceHeldCardError)
    detail_rx = classify_audio_start_failure(raised_rx.value)
    assert (detail_rx.reason, detail_rx.detail_reason) == (
        "other",
        "override_not_found",
    )
    with pytest.raises(AudioDeviceSelectionError) as raised_tx:
        await driver.start_tx()
    assert not isinstance(raised_tx.value, AudioDeviceHeldCardError)
    detail_tx = classify_audio_start_failure(raised_tx.value)
    assert (detail_tx.reason, detail_tx.detail_reason) == (
        "other",
        "override_not_found",
    )


async def test_saved_device_for_one_direction_both_held_refuses_both_as_in_use(
    monkeypatch, tmp_path
):
    """A saved device for receive only, both directions held: receive AND
    transmit are refused as held. The transmit side shares receive's
    override_not_found and keeps ITS missing_direction (changed from the
    third pass, which invented "tx"). Fails on the old head (busy error
    with an invented direction)."""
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
    with pytest.raises(AudioDeviceHeldCardError) as raised_rx:
        await driver.start_rx(lambda _frame: None)
    detail_rx = classify_audio_start_failure(raised_rx.value)
    assert (detail_rx.reason, detail_rx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail_rx.missing_direction == "rx"
    with pytest.raises(AudioDeviceHeldCardError) as raised_tx:
        await driver.start_tx()
    detail_tx = classify_audio_start_failure(raised_tx.value)
    assert (detail_tx.reason, detail_tx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    # The shared override_not_found refusal says "rx" (the direction the
    # selector was saved for); the replacement copies, never invents.
    assert detail_tx.missing_direction == "rx"


@pytest.mark.parametrize(
    "held,listed,starts,refused,missing",
    [("p", CAPTURE_3, "rx", "tx", "tx"), ("c", RENDER_3, "tx", "rx", "rx")],
    ids=["playback-held", "capture-held"],
)
async def test_one_direction_held_judged_by_itself(
    monkeypatch, tmp_path, held, listed, starts, refused, missing
):
    """A one-direction codec whose missing side is held: the other direction
    starts, the held one is device_in_use with the missing side's own
    missing_direction (the MOR-6241 consumers still see "tx" for a held
    playback). Fails on the old head (busy error type)."""
    driver, backend, _, _ = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [listed, PCH]
    )
    _hold(tmp_path / "proc", 1, held, HELD)
    if starts == "rx":
        await driver.start_rx(lambda _frame: None)
    else:
        await driver.start_tx()
    with pytest.raises(AudioDeviceHeldCardError) as raised:
        if refused == "tx":
            await driver.start_tx()
        else:
            await driver.start_rx(lambda _frame: None)
    assert not isinstance(raised.value, AudioDeviceBusyError)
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
    keeps the plain no_codec. Fails on the old head (busy error type)."""
    driver, _, _, _ = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [PCH]
    )
    _hold(tmp_path / "proc", 1, "c", HELD)
    with pytest.raises(AudioDeviceHeldCardError) as raised_rx:
        await driver.start_rx(lambda _frame: None)
    assert not isinstance(raised_rx.value, AudioDeviceBusyError)
    with pytest.raises(WindowsAudioTopologyError) as raised:
        await driver.start_tx()
    assert raised.value.refusal.reason == "no_codec"


async def test_unlisted_card_capture_closed_playback_held_refuses_tx_as_in_use(
    monkeypatch, tmp_path
):
    """The unlisted card with capture closed and playback held: a transmit
    start is device_in_use / card_held_not_listed; its missing_direction
    stays None — copied from the no_codec refusal, which has none (changed
    from the third pass's invented "tx"). A receive start keeps the plain
    no_codec from its side. Fails on the old head."""
    driver, _, procroot, _ = _driver(
        monkeypatch, tmp_path, "IC-7610", [_card("IC-7610", BOTH)], [PCH]
    )
    _hold(procroot, 1, "c", CLOSED)
    _hold(procroot, 1, "p", HELD)
    with pytest.raises(AudioDeviceHeldCardError) as raised_tx:
        await driver.start_tx()
    detail_tx = classify_audio_start_failure(raised_tx.value)
    assert (detail_tx.reason, detail_tx.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail_tx.missing_direction is None
    with pytest.raises(WindowsAudioTopologyError) as raised_rx:
        await driver.start_rx(lambda _frame: None)
    assert raised_rx.value.refusal.reason == "no_codec"


# --- Free, unknown or unproven: today's refusal, byte for byte ----------------


@pytest.mark.parametrize("case", ["closed", "missing", "own-handle", "stale"])
async def test_a_free_or_unknown_card_keeps_todays_refusal(monkeypatch, tmp_path, case):
    """The card is free, its status is missing, it is held by THIS process
    (changed from the owner_pid check of the third pass: ours is an open
    handle under /proc/self/fd — fails on the old head, which read a
    thread id), or its status reads held but the cached card number now
    belongs to another device, so the verdict stays unknown (guards for
    unchanged behaviour, passing on main)."""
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
    elif case == "own-handle":
        _hold(procroot, 1, "c", HELD)
        (procroot / "self/fd/7").symlink_to("/dev/snd/pcmC1D0c")
    elif case == "stale":
        _hold(procroot, 1, "c", HELD)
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


async def test_declared_ids_and_another_two_direction_card_held_keeps_refusal(
    monkeypatch, tmp_path
):
    """The profile declares the codec's VID:PID and the one unlisted card
    on the hub is ANOTHER two-direction card, held: the card's own two
    directions are no proof next to a declaration, so no card is named
    and today's no_codec stays. Fails on the old head (the other card was
    named and reported held)."""
    other = ("/sys/bus/usb/devices/1-3", "FFFF", "0001", "USB Audio CODEC", BOTH)
    driver, _, procroot, _ = _driver(monkeypatch, tmp_path, "FTX-1", [other], [PCH])
    _hold(procroot, 1, "c", HELD)
    _hold(procroot, 1, "p", HELD)
    with pytest.raises(WindowsAudioTopologyError) as raised:
        await driver.start_rx(lambda _frame: None)
    assert raised.value.refusal.reason == "no_codec"


# --- The status text and the own-handle verdict ---------------------------------


def _held_check(tmp_path, status, *, own_fd=False):
    """The real verdict on a fake tree whose card1 status is *status*."""
    sysroot, procroot = _tree(tmp_path, [CODEC])
    _hold(procroot, 1, "c", status)
    if own_fd:
        (procroot / "self/fd/7").symlink_to("/dev/snd/pcmC1D0c")
    row = {"device": "card1", "path": CODEC + ":1.0"}
    return _REAL_HELD(row, "capture", sysfs_root=str(sysroot), proc_root=str(procroot))


async def test_own_open_handle_is_not_a_holder(tmp_path):
    """One of /proc/self/fd/* links to the direction's device node: the
    card is ours, not held (the kernel's owner_pid is a thread id and the
    opening thread may have ended, so it proves nothing). Fails on the old
    head (no descriptor check)."""
    assert _held_check(tmp_path, HELD, own_fd=True) is False


async def test_empty_status_is_unknown(tmp_path):
    """An empty status file is no recognised state: unknown. Fails on the
    old head (read as held)."""
    assert _held_check(tmp_path, "") is None


async def test_unknown_status_text_is_unknown(tmp_path):
    """A status that is no recognised open state and no ``closed`` (an
    error text) is unknown. Fails on the old head (read as held)."""
    assert _held_check(tmp_path, "STATUS INFO\npower: D3\n") is None


async def test_kernel_format_with_a_foreign_owner_is_held(tmp_path):
    """The kernel's real format (``owner_pid   : 4242``, spaces before the
    colon) whose owner is not this process: held. Guard for the recognised
    open state (passes on the old head too)."""
    status = "state: RUNNING\nowner_pid   : 4242\ntrigger_time: 1234.567890\n"
    assert _held_check(tmp_path, status) is True


# --- Held, then free: the re-scan and retry of the replaced refusal -------------


async def test_held_at_the_first_look_free_at_the_rescan_one_start_succeeds(
    monkeypatch, tmp_path
):
    """The card is held at the first look and free at the re-scan: ONE
    start succeeds, receive and transmit — the held-card refusal goes
    through the device re-scan and one retry exactly like the no_codec
    refusal it replaces. Fails on the old head (the busy error was
    re-raised without a re-scan, so the one start raised)."""
    driver, backend, procroot, box = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        refreshing=True,
    )
    _hold(procroot, 1, "c", HELD)
    _hold(procroot, 1, "p", HELD)

    def refresh():
        _hold(procroot, 1, "c", CLOSED)
        _hold(procroot, 1, "p", CLOSED)
        box["listing"] = [("capture+render", 3, "USB Audio CODEC (hw:1,0)"), PCH]
        backend.add_device(_info(3, "USB Audio CODEC (hw:1,0)", 2, 2))
        return True

    monkeypatch.setattr(backend, "refresh_devices", refresh)
    await driver.start_rx(lambda _frame: None)
    assert len(backend.rx_streams) == 1
    assert driver.selected_rx_device.index == 3
    await driver.start_tx()
    assert driver.selected_tx_device.index == 3
    await driver.stop_tx()
    await driver.stop_rx()


async def test_held_tx_lease_survives_its_first_frame_and_transmits_once_free(
    monkeypatch, tmp_path
):
    """A held transmit lease without a listener, the card not listed at
    all and held: the first frame fails like the no_codec it replaces —
    the lease is kept and a device re-scan runs (on the old head the busy
    error ended the start without a re-scan, and invented "tx" as the
    direction); after the card is free the next frame transmits."""
    from rigplane.audio.bus import AudioBus
    from rigplane.audio.session import AudioSession
    from rigplane.core.types import AudioCodec

    class _LeaseRadio:
        audio_codec = AudioCodec.PCM_1CH_16BIT
        audio_tx_codec = AudioCodec.PCM_1CH_16BIT
        audio_sample_rate = 48_000
        connected = True

        def __init__(self, driver):
            self._audio_driver = driver
            self.audio_bus = AudioBus(self)
            self.audio_session = AudioSession(self)
            self.frames: list[bytes] = []

        async def start_rx(self, callback, **_):
            await self._audio_driver.start_rx(callback)

        async def stop_rx(self):
            await self._audio_driver.stop_rx()

        async def start_tx(self):
            await self._audio_driver.start_tx()

        async def stop_tx(self):
            await self._audio_driver.stop_tx()

        async def push_tx(self, data: bytes):
            await self._audio_driver._push_tx_pcm(data)
            self.frames.append(data)

    driver, backend, procroot, box = _driver(
        monkeypatch,
        tmp_path,
        "IC-7610",
        [_card("IC-7610", BOTH)],
        [PCH],
        refreshing=True,
    )
    _hold(procroot, 1, "c", HELD)
    _hold(procroot, 1, "p", HELD)
    radio = _LeaseRadio(driver)
    session = radio.audio_session
    lease = await session.acquire_tx("test")
    with pytest.raises(AudioDeviceHeldCardError) as raised:
        await lease.push(b"\x00" * 640)
    detail = classify_audio_start_failure(raised.value)
    assert (detail.reason, detail.detail_reason) == (
        "device_in_use",
        "card_held_not_listed",
    )
    assert detail.missing_direction is None
    assert not lease.released, "the first frame ended the lease"
    assert backend.refresh_devices_calls >= 1, "no re-scan for the refusal"
    assert not driver.tx_running

    def refresh():
        _hold(procroot, 1, "c", CLOSED)
        _hold(procroot, 1, "p", CLOSED)
        box["listing"] = [("capture+render", 3, "USB Audio CODEC (hw:1,0)"), PCH]
        backend.add_device(_info(3, "USB Audio CODEC (hw:1,0)", 2, 2))
        return True

    monkeypatch.setattr(backend, "refresh_devices", refresh)
    await lease.push(b"\x01" * 640)
    assert driver.tx_running
    assert radio.frames == [b"\x01" * 640]
    await lease.release()
    assert not driver.tx_running


# --- The bridge keeps the MOR-6241 RX-only degradation -------------------------


async def test_bridge_held_playback_goes_rx_only(monkeypatch):
    """A held-card refusal with missing_direction "tx" keeps the bridge's
    receive running without transmit. Fails on main (no typed held-card
    refusal existed)."""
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
            raise AudioDeviceHeldCardError(
                "The radio's sound card is in use and was not listed.",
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


# --- Through the real session and repair (Linux profile) -----------------------


def _linux_repair_rig(clock, monkeypatch, root, held):
    """A ``_power_cycle_rig`` replacement on a fake Linux tree (MOR-6256).

    The same Yaesu FTX-1 rig as the macOS one of
    ``tests/test_mor6056_real_power_cycle.py`` — real radio, real USB
    driver, real session, fake cable and sound card — but with the Linux
    sysfs/proc tree of ``tests/test_usb_pairing_linux.py`` and a
    held-verdict the test controls per direction.
    """
    import functools
    from types import SimpleNamespace

    from test_mor6056_real_power_cycle import (
        _PowerCycleBackend,
        _PowerCyclePump,
        _bench_replies,
    )
    from test_serial_link_health import _Cable
    from test_usb_pairing_linux import _linux_tree

    from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo
    from rigplane.backends.yaesu_cat import transport as cat_transport
    from rigplane.backends.yaesu_cat.poller import YaesuCatPoller
    from rigplane.backends.yaesu_cat.radio import YaesuCatRadio

    sd, _identity, _ = _linux_tree(root, monkeypatch, profile="FTX-1")
    backend = _PowerCycleBackend(
        [
            AudioDeviceInfo(
                id=AudioDeviceId(index),
                name=row["name"],
                input_channels=row["max_input_channels"],
                output_channels=row["max_output_channels"],
            )
            for index, row in enumerate(sd.query_devices())
        ]
    )
    monkeypatch.setattr(usb_driver, "PortAudioBackend", lambda *args, **kw: backend)
    monkeypatch.setattr(usb_driver.platform, "system", lambda: "Linux")
    monkeypatch.setattr(usb_driver, "_get_uid_map", lambda: {})
    monkeypatch.setattr(usb_driver, "_extract_sounddevice_module", lambda _: sd)
    monkeypatch.setattr(
        _usb_raw_linux,
        "alsa_direction_held",
        lambda row, flow, **_: held[flow],
    )
    cable = _Cable("yaesu")
    cable.reply_overrides = _bench_replies()
    cable.reply_overrides.update(
        {
            b"FA;": b"FA014074000;",
            b"IF;": b"IF00000014074000+000000200003;",
            b"FB;": b"FB014074000;",
            b"MD0;": b"MD02;",
            b"MD1;": b"MD12;",
        }
    )
    monkeypatch.setattr(cat_transport, "open_serial_port", cable.open)
    radio = YaesuCatRadio(device=PORT, profile="ftx1")
    driver = radio._audio_driver
    pump = _PowerCyclePump(clock, driver, 6.0)
    monkeypatch.setattr(
        _usb_raw_linux,
        "read_raw_linux",
        pump.wrap_reader(functools.partial(_usb_raw_linux.read_raw_linux, str(root))),
    )
    poller = YaesuCatPoller(radio)
    driver._monotonic = clock
    # One time base (MOR-607): the session liveness watchdog and the bus RX
    # heartbeat share the virtual clock.
    session = radio.audio_session
    session._monotonic = clock
    session._bus._monotonic = clock
    return SimpleNamespace(
        radio=radio,
        driver=driver,
        backend=backend,
        cable=cable,
        pump=pump,
        poller=poller,
    )


@virtual_clock(real_timeout_s=300)
async def test_repair_recovers_when_the_returned_card_is_held_then_freed(
    clock, monkeypatch, tmp_path
):
    """Through the real session and repair on the Linux profile: the sound
    card comes back held by another program for the first repair round —
    PortAudio leaves it out — and the re-scan of the retry the held-card
    refusal owes (as the no_codec it replaces has on main) finds it free:
    receive comes back in the one round, no ``rx_restore_failed``. On the
    old head the busy error skipped the re-scan, so nothing ever freed the
    card (fails there)."""
    import test_mor6056_tx_during_repair as tx_repair
    from test_mor6056_one_direction_repair import _Card, _one_round_spent
    from test_mor6056_real_power_cycle import (
        _expect_block,
        _inject_newest,
        _wait_capture_back,
    )

    held = {"capture": False, "render": False}
    monkeypatch.setattr(
        tx_repair,
        "_power_cycle_rig",
        lambda personality, clk, mp: _linux_repair_rig(clk, mp, tmp_path, held),
    )
    rig = await tx_repair._listening(clock, monkeypatch, "yaesu")
    card = _Card(rig)
    card_refresh = rig.backend.refresh_devices
    refusals = []
    select_devices = rig.driver._select_devices_bounded

    async def recording_select_devices(*, direction):
        try:
            return await select_devices(direction=direction)
        except Exception as exc:
            refusals.append(exc)
            raise

    monkeypatch.setattr(rig.driver, "_select_devices_bounded", recording_select_devices)
    # While the card is held PortAudio leaves it out: the enumeration the
    # selection reads drops the codec's records for exactly as long as the
    # card is held (the rig's fake sd module lists them statically).
    from dataclasses import replace

    full = usb_driver._read_portaudio_enumeration(
        usb_driver._extract_sounddevice_module(rig.backend)
    )

    def held_aware_enumeration(module):
        if not held["capture"]:
            return full
        return replace(
            full,
            devices=tuple(
                record for record in full.devices if "CODEC" not in record.name
            ),
        )

    monkeypatch.setattr(
        usb_driver, "_read_portaudio_enumeration", held_aware_enumeration
    )

    def held_aware_refresh():
        # The re-scan is when PortAudio opens the card again: it reads free
        # from then on, and the pending listing becomes visible.
        held["capture"] = held["render"] = False
        return card_refresh()

    try:
        monkeypatch.setattr(rig.backend, "refresh_devices", held_aware_refresh)
        card.vanish(rig)
        card.back(capture=True, playback=True)
        held["capture"] = held["render"] = True
        await _one_round_spent(rig)
        assert rig.backend.refresh_devices_calls >= 1, (
            "the held-card refusal went without the re-scan"
        )
        assert any(isinstance(exc, AudioDeviceHeldCardError) for exc in refusals), (
            "the repair never met the held-card refusal"
        )
        await _wait_capture_back(
            rig, rig.old_capture, "receive back once the card is free"
        )
        await _inject_newest(rig, rig.pump, 2)
        await _expect_block(rig.reader, rig.pump, 2)
        assert not rig.session.rx_restore_failed, "a failure was reported"
        assert rig.driver.rx_running
    finally:
        await tx_repair._close(rig)
