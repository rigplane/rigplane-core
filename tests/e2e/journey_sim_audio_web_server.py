"""WebServer target for the MOR-6689 radio-USB-vanish journey spec.

The real ``WebServer`` serves the real ``YaesuCatRadio`` connected over
``socket://`` to the FTX-1 serial simulator
(``rigplane_testkit/sim/serve.py: _ftx1_backend``'s fake, on the shared
``TcpEndpoint``), and the radio's real ``UsbAudioDriver`` runs on the
simulated radio USB sound device from
``rigplane_testkit/usb_audio.py``. The sound device is bound to the serial
fake, so the fake's ``usb_vanish`` / ``usb_reappear`` take the sound device
with the CAT port, the way a powered-off radio takes both.

Local control seam: ``--usb-seam-file``. While the file holds the word
``vanish`` the radio's USB is gone; while it is absent or holds anything
else the USB is present. The spec writes and removes the file; this
process only watches it. No production code is touched.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import tempfile
from pathlib import Path

from rigplane.audio.backend import AudioDeviceId, AudioDeviceInfo
from rigplane.audio.usb_driver import AudioDeviceConfig, UsbAudioDriver
from rigplane.backends.yaesu_cat.radio import YaesuCatRadio
from rigplane.profiles.rig_loader import load_rig
from rigplane.web.server import WebConfig, WebServer

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from rigplane_testkit.serial.endpoints import TcpEndpoint  # noqa: E402
from rigplane_testkit.sim.adapters.yaesu_cat import YaesuCatSerialFake  # noqa: E402
from rigplane_testkit.usb_audio import SimulatedRadioUsbAudioBackend  # noqa: E402

# The FTX-1 USB sound device as the profile declares it: a stereo-native
# codec (rigs/ftx1.toml [audio]) whose name shape is the one the production
# driver tests use for the Yaesu codec. Facts live here as data; the
# backend itself carries no model branch.
_FTX1_AUDIO_DEVICE = AudioDeviceInfo(
    id=AudioDeviceId(7),
    name="Yaesu USB Audio",
    input_channels=2,
    output_channels=2,
    default_samplerate=48_000,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=18782, type=int)
    parser.add_argument("--static-dir", default=ROOT / "frontend" / "dist", type=Path)
    parser.add_argument(
        "--usb-seam-file",
        default=None,
        type=Path,
        help="while this file holds 'vanish', the radio's USB (CAT + sound) is gone; "
        "the default is in the OS temporary directory, named after --port, "
        "like the journey config and spec",
    )
    return parser.parse_args()


async def _usb_seam(fake: YaesuCatSerialFake, seam_file: Path) -> None:
    """Watch the seam file; vanish/reappear the radio's USB on its edges."""
    vanished = False
    while True:
        try:
            gone = seam_file.read_text().strip() == "vanish"
        except FileNotFoundError:
            gone = False
        if gone and not vanished:
            fake.usb_vanish(at=0.0)
            vanished = True
        elif not gone and vanished:
            fake.usb_reappear(after=0.0)
            vanished = False
        await asyncio.sleep(0.05)


async def run() -> None:
    args = parse_args()
    if not args.static_dir.is_dir():
        raise SystemExit(f"frontend build is missing: {args.static_dir}")

    fake = YaesuCatSerialFake.from_profile(ROOT)
    rig = load_rig(ROOT / "rigs" / "ftx1.toml")
    backend = SimulatedRadioUsbAudioBackend(_FTX1_AUDIO_DEVICE)
    backend.bind_usb_presence(fake)
    driver = UsbAudioDriver(
        AudioDeviceConfig(
            sample_rate=48_000,
            channels=1,
            frame_ms=20,
            rx_audio_channel=rig.rx_audio_channel,
        ),
        backend=backend,
    )
    endpoint = TcpEndpoint(fake, host="127.0.0.1")
    await endpoint.start()
    radio = YaesuCatRadio(
        device=endpoint.device_url, profile="ftx1", audio_driver=driver
    )
    seam_task: asyncio.Task[None] | None = None
    try:
        await radio.connect()
        server = WebServer(
            radio,
            WebConfig(
                host=args.host,
                port=args.port,
                static_dir=args.static_dir,
                radio_model=radio.model,
                discovery=False,
            ),
        )
        seam_file = args.usb_seam_file or (
            Path(tempfile.gettempdir()) / f"mor-6689-usb-seam-{args.port}"
        )
        # A killed earlier run can leave this file holding 'vanish'; the
        # radio must not start vanished because of that leftover, so clear
        # it before the watcher starts reading it.
        seam_file.unlink(missing_ok=True)
        seam_task = asyncio.get_running_loop().create_task(
            _usb_seam(fake, seam_file)
        )
        try:
            await server.serve_forever(
                on_started=lambda: print(
                    f"FTX-1 sim-audio journey ready at http://{args.host}:{args.port}/?ui=v2",
                    flush=True,
                )
            )
        finally:
            if seam_task is not None:
                seam_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await seam_task
    finally:
        with contextlib.suppress(Exception):
            await radio.disconnect()
        await endpoint.stop()


if __name__ == "__main__":
    asyncio.run(run())
