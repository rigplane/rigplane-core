"""A simulated radio USB sound device that follows the radio's USB (MOR-6689).

A real USB radio that is powered off loses both its CAT serial port and its
USB sound device. The serial fakes already model the port
(``usb_vanish`` / ``usb_reappear``); this module models the sound device so
the two vanish together, the way they do on the bench.

:class:`SimulatedRadioUsbAudioBackend` is a
:class:`~rigplane.audio.backend.RefreshingFakeAudioBackend` holding one
radio sound device (the caller supplies its
:class:`~rigplane.audio.backend.AudioDeviceInfo` — name, channels and rates
are data, so any serial fake radio can use it, not only one model). Bind it
to a serial fake with :meth:`SimulatedRadioUsbAudioBackend.bind_usb_presence`;
the fake then tells it about every ``usb_vanish`` / ``usb_reappear``:

- on vanish the device leaves :meth:`list_devices`, a new open on it fails
  the way the plain fake's unknown-device open fails, and an already open
  capture stream dies the way a pulled USB sound card does — its PortAudio
  callback simply never fires again, so no more frames arrive while the
  stream object still reads as running (the shape
  ``tests/test_mor6056_real_power_cycle.py`` documents for the real card and
  the shape the production silence watchdog and repair loop are built on);
- on reappear the device is listed again and a new open delivers frames
  again. The dead stream never resumes: a new stream is a new open, exactly
  like a re-plugged card.

While present and running, a capture (or the capture leg of a duplex)
stream delivers non-silent PCM frames on its own thread at the opened
frame cadence — the PortAudio callback shape — so a listener can see sound
without any test injecting frames by hand.
"""

from __future__ import annotations

import math
import struct
import threading
from collections.abc import Callable

from rigplane.audio.backend import (
    AudioDeviceId,
    AudioDeviceInfo,
    FakeDuplexStream,
    FakeRxStream,
    RefreshingFakeAudioBackend,
    TxPlayoutPolicy,
)

__all__ = [
    "SimulatedRadioUsbAudioBackend",
    "SimulatedUsbDuplexStream",
    "SimulatedUsbRxStream",
    "UsbPresenceListeners",
]

# The delivered tone: 1 kHz at a quarter of full scale. One frame block is
# built once per stream and delivered repeatedly; it is non-silent at any
# rate because it holds samples of that sine, not zeros.
_TONE_HZ = 1_000.0
_TONE_AMPLITUDE = 8_192


class UsbPresenceListeners:
    """Mixin for serial fakes: tell listeners when the USB device goes/returns.

    The listener registry is created lazily so the mixin needs no
    ``__init__`` cooperation from the fake. A listener takes one bool:
    ``True`` when the device is present again, ``False`` when it vanished.
    """

    def add_usb_presence_listener(self, listener: Callable[[bool], None]) -> None:
        """Register *listener* for USB presence changes (idempotent)."""
        listeners = getattr(self, "_usb_presence_listeners", None)
        if listeners is None:
            listeners = []
            self._usb_presence_listeners = listeners  # type: ignore[attr-defined]
        if listener not in listeners:
            listeners.append(listener)

    def _notify_usb_presence(self, present: bool) -> None:
        for listener in list(getattr(self, "_usb_presence_listeners", [])):
            listener(present)


class _PcmToneGenerator:
    """One thread delivering non-silent PCM frames until ``stop``.

    ``stop`` serves both the ordinary close and the pulled-card death: in
    both cases this stream object never delivers again (a return opens a
    new stream object, never resumes this one).
    """

    def __init__(
        self,
        *,
        sample_rate: int,
        channels: int,
        frame_ms: int,
    ) -> None:
        samples = max(1, sample_rate * frame_ms // 1000)
        self._interval_s = frame_ms / 1000.0
        self._frame = self._tone_frame(samples, max(1, channels), sample_rate)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()

    @staticmethod
    def _tone_frame(samples: int, channels: int, sample_rate: int) -> bytes:
        values: list[int] = []
        for index in range(samples):
            sample = round(
                _TONE_AMPLITUDE
                * math.sin(2.0 * math.pi * _TONE_HZ * index / sample_rate)
            )
            values.extend([sample] * channels)
        return struct.pack(f"<{len(values)}h", *values)

    def start(self, callback: Callable[[bytes], None]) -> None:
        def run() -> None:
            while not self._stop.wait(self._interval_s):
                try:
                    callback(self._frame)
                except Exception:
                    return  # a gone consumer ends delivery, like a dead card

        # Hold the lock across the assignment and Thread.start(): a stop()
        # landing between them would otherwise join a thread that was never
        # started, and that RuntimeError would abort the caller (the USB
        # presence fan-out) before it finished its own teardown.
        with self._thread_lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=run, name="simulated-usb-audio-rx", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._thread_lock:
            thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, self._interval_s * 4))


class SimulatedUsbRxStream(FakeRxStream):
    """A fake capture stream that delivers tone frames while its device lives."""

    def __init__(
        self, *, sample_rate: int, channels: int, frame_ms: int, **kwargs: object
    ) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._generator = _PcmToneGenerator(
            sample_rate=sample_rate, channels=channels, frame_ms=frame_ms
        )

    async def start(self, callback: Callable[[bytes], None]) -> None:
        await super().start(callback)
        self._generator.start(callback)

    async def stop(self) -> None:
        self._generator.stop()
        await super().stop()

    def device_gone(self) -> None:
        """The card was pulled: no frame ever arrives on this stream again.

        The stream still reads as running, exactly like the real capture of
        a powered-off USB codec documented in
        ``tests/test_mor6056_real_power_cycle.py``; only a later ordinary
        ``stop()`` (the production repair's close) retires it.
        """
        self._generator.stop()


class SimulatedUsbDuplexStream(FakeDuplexStream):
    """The duplex twin of :class:`SimulatedUsbRxStream` (capture leg tones)."""

    def __init__(
        self, *, sample_rate: int, channels: int, frame_ms: int, **kwargs: object
    ) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._generator = _PcmToneGenerator(
            sample_rate=sample_rate, channels=channels, frame_ms=frame_ms
        )

    async def start(self, callback: Callable[[bytes], None]) -> None:
        await super().start(callback)
        self._generator.start(callback)

    async def stop(self) -> None:
        self._generator.stop()
        await super().stop()

    def device_gone(self) -> None:
        """See :meth:`SimulatedUsbRxStream.device_gone`."""
        self._generator.stop()


class SimulatedRadioUsbAudioBackend(RefreshingFakeAudioBackend):
    """A refreshing fake backend whose one radio sound device follows USB presence.

    ``radio_device`` is the radio's sound device as data (name, channel
    counts, rates); every other listed device is passed in ``devices`` and
    never follows the radio. The backend starts with the device present.
    """

    def __init__(
        self,
        radio_device: AudioDeviceInfo,
        *,
        devices: list[AudioDeviceInfo] | None = None,
        **kwargs: object,
    ) -> None:
        others = [device for device in (devices or []) if device.id != radio_device.id]
        super().__init__([*others, radio_device], **kwargs)  # type: ignore[arg-type]
        self.radio_device = radio_device
        self.usb_present = True

    def bind_usb_presence(
        self, radio: UsbPresenceListeners
    ) -> SimulatedRadioUsbAudioBackend:
        """Follow *radio*'s ``usb_vanish`` / ``usb_reappear`` from now on."""
        radio.add_usb_presence_listener(self._on_usb_presence)
        return self

    def _on_usb_presence(self, present: bool) -> None:
        if present:
            self.usb_reappear()
        else:
            self.usb_vanish()

    def usb_vanish(self) -> None:
        """The radio's USB went away: unlist its sound device, kill its streams."""
        self.usb_present = False
        self._devices = [
            device for device in self._devices if device.id != self.radio_device.id
        ]
        for stream in (*self.rx_streams, *self.duplex_streams):
            if isinstance(stream, (SimulatedUsbRxStream, SimulatedUsbDuplexStream)):
                stream.device_gone()

    def usb_reappear(self) -> None:
        """The radio's USB is back: list its sound device again."""
        self.usb_present = True
        if not any(device.id == self.radio_device.id for device in self._devices):
            self.add_device(self.radio_device)

    def remove_devices(self) -> None:
        """Remove every device (inherited helper): open radio streams die too."""
        super().remove_devices()
        self.usb_present = False
        for stream in (*self.rx_streams, *self.duplex_streams):
            if isinstance(stream, (SimulatedUsbRxStream, SimulatedUsbDuplexStream)):
                stream.device_gone()

    def open_rx(
        self,
        device: AudioDeviceId,
        *,
        sample_rate: int = 48_000,
        channels: int = 1,
        frame_ms: int = 20,
        deliver_channels: int | None = None,
        rx_audio_channel: str = "mix",
    ) -> FakeRxStream:
        if AudioDeviceId(device) != self.radio_device.id:
            return super().open_rx(
                device,
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                deliver_channels=deliver_channels,
                rx_audio_channel=rx_audio_channel,
            )
        if not any(listed.id == device for listed in self._devices):
            raise ValueError(f"Unknown device id {device}")
        stream = SimulatedUsbRxStream(
            sample_rate=sample_rate,
            channels=deliver_channels if deliver_channels is not None else channels,
            frame_ms=frame_ms,
            block_open=self.block_rx_open,
            **self._strict_stream_kwargs(device),
        )
        self.rx_streams.append(stream)
        return stream

    def open_duplex(
        self,
        device: AudioDeviceId,
        *,
        sample_rate: int = 48_000,
        channels: int = 1,
        frame_ms: int = 20,
        deliver_channels: int | None = None,
        rx_audio_channel: str = "mix",
        tx_channels: int | None = None,
        tx_playout: TxPlayoutPolicy = "adaptive",
    ) -> FakeDuplexStream:
        if AudioDeviceId(device) != self.radio_device.id:
            return super().open_duplex(
                device,
                sample_rate=sample_rate,
                channels=channels,
                frame_ms=frame_ms,
                deliver_channels=deliver_channels,
                rx_audio_channel=rx_audio_channel,
                tx_channels=tx_channels,
                tx_playout=tx_playout,
            )
        if not any(listed.id == device for listed in self._devices):
            raise ValueError(f"Unknown device id {device}")
        stream = SimulatedUsbDuplexStream(
            sample_rate=sample_rate,
            channels=deliver_channels if deliver_channels is not None else channels,
            frame_ms=frame_ms,
            block_open=self.block_duplex_open,
            tx_playout=tx_playout,
            **self._strict_stream_kwargs(device),
        )
        self.duplex_streams.append(stream)
        return stream
