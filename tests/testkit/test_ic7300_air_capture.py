"""IC-7300 air capture driver: the write gate and a rehearsal on the fake."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterator
import contextlib
from datetime import datetime, timezone
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

from rigplane.backends import _icom_serial_base
from rigplane.backends.icom7610.drivers import serial_civ_link
from rigplane.core import civ as civ_module
from rigplane.runtime import _civ_rx
from rigplane.testing.timing import VirtualClock
from rigplane_testkit.serial import CivSerialFake
from rigplane_testkit.serial import civ_serial as civ_serial_module
from rigplane_testkit.serial import recorder as recorder_module

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load():
    path = REPO_ROOT / "scripts" / "ic7300_capture" / "air_capture.py"
    spec = importlib.util.spec_from_file_location("ic7300_air_capture", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


air = _load()


@pytest.mark.parametrize(
    "body",
    [
        "050000074100",  # 14.074 MHz... as 5 BCD bytes
        "0601",  # USB
        "060301",  # CW, filter 1
        "26000100" + "01",  # selected VFO: USB, data on, filter
        "1a060101",  # data mode on, filter 1
        "2715000000500000",  # scope span
        "271400",  # scope mode centre
        "160202",  # preamp 2
        "160200",  # preamp off
    ],
)
def test_tuning_writes_are_allowed(body: str) -> None:
    assert air.write_allowed(bytes.fromhex(body)), body


@pytest.mark.parametrize(
    "body",
    [
        "1c0001",  # PTT
        "1c0101",  # tuner
        "180001",  # power
        "17ff",  # CW stop / send
        "0e01",  # scan
        "07d1",  # VFO select
        "050000000000" + "00",  # frequency with a stray byte
        "05ffffffffff",  # not BCD
        "050000000000",  # 0 Hz: outside the HF/6 m range
        "0610",  # not a mode
        "1a0500010099",  # menu write
        "1a060201",  # data-mode value out of range
        "14010128",  # AF level
    ],
)
def test_everything_else_is_refused(body: str) -> None:
    assert not air.write_allowed(bytes.fromhex(body)), body


class _StubAudio:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.started = self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> dict:
        self.stopped = True
        self.path.write_bytes(b"RIFF")
        return {"format": "stub"}


@contextlib.contextmanager
def _virtual_clip_time(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> Iterator[None]:
    """Run the clip (radio, fake, bridge, capture script) on ``clock``.

    Same shape as the serial identity-chain helper: the test's own loop is
    already virtual (the ``virtual_clock`` fixture covers ``asyncio.sleep`` /
    ``wait_for``), and the modules below also read the monotonic clock
    directly, so the clock is scoped into them; their real ``asyncio`` API is
    kept so their sleeps stay timers a pump ``elapse()`` fires in order.
    """

    with monkeypatch.context() as scoped:
        for module in (
            _icom_serial_base,
            serial_civ_link,
            _civ_rx,
            civ_module,
            civ_serial_module,
            recorder_module,
            air,
        ):
            clock.scope_to(scoped, module)
            scoped.setattr(module, "asyncio", asyncio)
        yield


async def _pump_clock(clock: VirtualClock) -> None:
    """Advance virtual time in small steps until cancelled.

    ``run_clip`` is one monolithic coroutine: its settle sleeps and the
    radio's CI-V answer windows are timers on the virtual loop that nobody
    else would fire. Small steps keep every window far from lapsing while
    real socket I/O between the radio, the bridge and the fake flows during
    each settle.

    MOR-5534: each step also costs its size in real time. A free-running
    pump advances virtual time as fast as the loop settles, so on a loaded
    host virtual seconds pass in tens of real milliseconds and a 2 s answer
    window lapses before the real reply bytes arrive (the failure's log
    showed the 115200 probe's reply arriving only during the 19200 sweep,
    and recorder stamps seconds apart for back-to-back exchanges). Pacing
    pins the virtual rate to at most the real rate, so the windows behave
    like real-clock windows again. The pace wait runs on a pool thread: on
    this virtual loop ``asyncio.sleep`` is itself a virtual timer and would
    never wake without the very elapse it is pacing.
    """
    loop = asyncio.get_running_loop()
    while True:
        await clock.elapse(0.05)
        await loop.run_in_executor(
            None, time.sleep, 0.05
        )  # real-time: pin the virtual rate to real time


def _fake_heard_tail(fake: CivSerialFake) -> str:
    """The last frames the fake heard, with the baud each arrived at."""
    try:
        heard = ",".join(f"{frame.command:#04x}" for frame in fake.commands[-8:])
        bauds = ",".join(str(b) for b in fake.frame_bauds[-8:])
    except Exception as exc:  # noqa: BLE001 — diagnostics must not mask
        return f"<unreadable: {exc!r}>"
    return f"[{heard or 'nothing'}] at bauds [{bauds or 'none'}]"


def _bridge_tail(out_dir: Path, rows: int = 6) -> str:
    """The last JSONL rows the recorder pumped (empty when it wrote none)."""
    try:
        latest = max(out_dir.glob("*.civ.jsonl"))
    except ValueError:
        return "<no recorder file>"
    try:
        tail = latest.read_text().splitlines()[-rows:]
    except OSError as exc:
        return f"<unreadable: {exc!r}>"
    return " | ".join(tail) if tail else "<recorder file empty>"


@pytest.mark.timeout(60)
async def test_clip_on_the_fake_tunes_records_and_restores(
    tmp_path, virtual_clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # MOR-5261: the tune used to race a real 2.0 s CI-V answer window
    # (``CoreRadio._civ_get_timeout``) against the in-process fake on the
    # same loop a loaded CI runner shares, and lost it about once per few
    # hundred runs (``TimeoutError: CI-V response timed out`` on the 05
    # set-frequency write). The clip now runs on the virtual clock: a real
    # stall freezes the answer window with the loop, so the reply still
    # arrives "in time" however late the host is.
    fake = CivSerialFake(echo=False, frequency_hz=7_100_000, mode=0x00)
    args = argparse.Namespace(
        clip="ft8",
        device="fake-tty",
        out_dir=str(tmp_path),
        baud=115200,
        radio_addr=0x94,
        freq_hz=14_074_000,
        mode="USB",
        data=False,
        seconds=0.3,
        slot_s=0,
        start_at=None,
        preamp=None,
        scope_span=None,
        no_scope=True,
        no_data_mode=True,
        no_audio=False,
    )
    audios: list[_StubAudio] = []

    def factory(path: Path) -> _StubAudio:
        audios.append(_StubAudio(path))
        return audios[-1]

    with _virtual_clip_time(monkeypatch, virtual_clock):
        pump = asyncio.get_running_loop().create_task(_pump_clock(virtual_clock))
        try:
            try:
                code = await air.run_clip(
                    args, opener=fake.opener, audio_factory=factory
                )
            except Exception as exc:
                # MOR-5534: the one full-suite failure was a CI-V answer
                # window lapsing in _snapshot's get_mode (the baud-fallback
                # warning in its log shows the first probe's reply arrived
                # late in real time, past its virtual window). Name what
                # the fake heard and what the bridge pumped, so the next
                # one tells a lost request from a lost reply.
                raise AssertionError(
                    "clip raised; fake heard "
                    f"{_fake_heard_tail(fake)}; bridge tail: "
                    f"{_bridge_tail(tmp_path)}"
                ) from exc
        finally:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pump
    assert code == 0
    assert fake.frequency_hz == 7_100_000 and fake.mode == 0x00  # restored
    assert audios[0].started and audios[0].stopped
    manifest = json.loads(next(tmp_path.glob("*.manifest.json")).read_text())
    assert manifest["restored_identical"] is True
    assert manifest["state_before"]["freq_hz"] == 7_100_000
    assert manifest["state_tuned"]["freq_hz"] == 14_074_000
    bodies = [w["body"] for w in manifest["writes_through_bridge"]]
    assert any(b.startswith("05") for b in bodies)  # tune
    assert manifest["files"].keys() >= {audios[0].path.name}


async def test_start_at_overrides_the_slot_wait_and_is_recorded(tmp_path) -> None:
    """``--start-at`` must set the audio start, not the next 15 s slot boundary."""
    fake = CivSerialFake(echo=False, frequency_hz=7_100_000, mode=0x00)

    # MOR-3920: run_clip used to sleep a fixed 0.5 s + 1.0 s while tuning
    # before reaching _wait_until, so any tight budget raced the wall clock
    # (the committed 2.5 s lost it on loaded CI runners; even with instant
    # settle sleeps ~0.33 s of real pre-work remained against a 0.5 s
    # budget). The test now drives time itself: the injected `clock` starts
    # at the anchor below and advances 1 ms per read, so the boundary poll
    # loop in _wait_until reaches the 0.5 s target after ~500 instant
    # iterations. Real elapsed time no longer matters, and 0.5 s still
    # proves the 15 s slot wait was overridden.
    async def instant_settle(_: float) -> None:
        return None

    anchor = datetime.now(timezone.utc).timestamp()
    state = {"now": anchor}

    def clock() -> float:
        state["now"] += 0.001
        return state["now"]

    target = datetime.fromtimestamp(anchor + 0.5, tz=timezone.utc)
    args = argparse.Namespace(
        clip="ft8",
        device="fake-tty",
        out_dir=str(tmp_path),
        baud=115200,
        radio_addr=0x94,
        freq_hz=14_074_000,
        mode="USB",
        data=False,
        seconds=0.2,
        slot_s=15,  # would wait for the next :00/:15/:30/:45 without start_at
        start_at=target.isoformat(),
        preamp=None,
        scope_span=None,
        no_scope=True,
        no_data_mode=True,
        no_audio=False,
    )
    audios: list[_StubAudio] = []

    def factory(path: Path) -> _StubAudio:
        audios.append(_StubAudio(path))
        return audios[-1]

    assert (
        await air.run_clip(
            args,
            opener=fake.opener,
            audio_factory=factory,
            sleep=instant_settle,
            clock=clock,
        )
        == 0
    )
    manifest = json.loads(next(tmp_path.glob("*.manifest.json")).read_text())
    started = datetime.fromisoformat(manifest["slot_start_wall_utc"])
    assert abs((started - target).total_seconds()) < 0.01


class _FlakyRadio:
    """Records the restore calls; the preamp restore fails."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def set_preamp(self, level):
        self.calls.append("preamp")
        raise TimeoutError("CI-V response timed out")

    async def set_mode(self, mode, filt):
        self.calls.append("mode")

    async def set_data_mode(self, on):
        self.calls.append("data_mode")

    async def set_freq(self, hz):
        self.calls.append("freq")


async def test_a_failed_restore_step_does_not_stop_the_others() -> None:
    radio = _FlakyRadio()
    before = {"freq_hz": 14_263_000, "mode": "USB", "filter": 2, "data_mode": False}
    errors = await air._restore(radio, before, tuned_preamp=0)
    assert radio.calls == ["preamp", "mode", "data_mode", "freq"]
    assert len(errors) == 1 and errors[0].startswith("preamp: TimeoutError")


def test_scope_switch_writes_are_logged_like_the_tuning_writes() -> None:
    guard = air.AirGuard(0x94, air.make_guard("IC-7300", 0x94))
    assert guard.allows(bytes.fromhex("fefe94e0271001fd"))  # scope panel on
    assert guard.allows(bytes.fromhex("fefe94e003fd"))  # a read: not logged
    assert guard.allows(bytes.fromhex("fefe94e0050040071400fd"))  # tuning
    assert not guard.allows(bytes.fromhex("fefe94e01c0001fd"))  # PTT
    assert [w["body"] for w in guard.writes] == ["271001", "050040071400"]


class _FakeStream:
    log: list[str] = []

    def __init__(self, **kwargs) -> None:
        self.callback = kwargs["callback"]
        _FakeStream.log.append("built")

    def start(self) -> None:
        _FakeStream.log.append("started")

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeSd:
    RawInputStream = _FakeStream

    @staticmethod
    def query_devices(index):
        return {
            "name": "fake codec",
            "default_samplerate": 8000,
            "max_input_channels": 2,
        }


def _chunk() -> bytes:
    return b"\x01\x00\x02\x00" * 80


def test_prepare_builds_the_stream_and_start_only_starts_it(tmp_path) -> None:
    _FakeStream.log = []
    rec = air.UsbAudioRecorder(1, tmp_path / "a.wav", sd_module=_FakeSd)
    rec.prepare()
    assert _FakeStream.log == ["built"]
    rec.start()
    assert _FakeStream.log == ["built", "started"]
    rec._callback(_chunk(), 80, None, None)
    stats = rec.stop()
    assert stats["valid"] is True and stats["frames"] == 80


def test_callback_status_flags_make_the_audio_invalid(tmp_path) -> None:
    rec = air.UsbAudioRecorder(1, tmp_path / "a.wav", sd_module=_FakeSd)
    rec.start()
    rec._callback(_chunk(), 80, None, "input overflow")
    stats = rec.stop()
    assert stats["valid"] is False
    assert stats["callback_status"] == {"input overflow": 1}


def test_a_failed_wav_write_is_reported_not_swallowed(tmp_path) -> None:
    rec = air.UsbAudioRecorder(1, tmp_path / "missing-dir" / "a.wav", sd_module=_FakeSd)
    rec.start()
    rec._thread.join(timeout=5)  # the writer thread dies on open
    rec._callback(_chunk(), 80, None, None)
    stats = rec.stop()
    assert stats["valid"] is False
    assert stats["writer_error"].startswith("FileNotFoundError")
    assert stats["frames"] == 0  # nothing is queued for a dead writer


def _args(tmp_path, **over):
    base = dict(
        clip="ft8", device="fake-tty", out_dir=str(tmp_path), baud=115200,
        radio_addr=0x94, freq_hz=14_074_000, mode="USB", data=False,
        seconds=0.1, slot_s=0, start_at=None, preamp=None, scope_span=None,
        no_scope=True, no_data_mode=False, no_audio=False,
    )  # fmt: skip
    base.update(over)
    return argparse.Namespace(**base)


async def test_unreadable_data_mode_refuses_before_changing_anything(tmp_path) -> None:
    fake = CivSerialFake(echo=False, frequency_hz=7_100_000, mode=0x00)
    fake.refuse_data_mode_read()  # a radio that NAKs the 1A 06 read
    with pytest.raises(RuntimeError, match="data mode"):
        await air.run_clip(_args(tmp_path), opener=fake.opener)
    assert fake.frequency_hz == 7_100_000 and fake.mode == 0x00  # untouched


class _ScopeRadio:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def restore_scope_session_state(self, state):
        self.calls.append("restore")
        raise TimeoutError("panel write timed out")

    async def disable_scope(self):
        self.calls.append("disable")


async def test_a_failed_panel_restore_still_turns_the_wave_output_off() -> None:
    radio = _ScopeRadio()
    before = {
        "freq_hz": 1, "mode": "USB", "filter": 1,
        "scope_panel": True, "scope_wave_output": False,
    }  # fmt: skip
    radio.set_mode = radio.set_freq = lambda *a: _noop()
    errors = await air._restore(radio, before, tuned_preamp=None)
    assert radio.calls == ["restore", "disable"]
    assert len(errors) == 1 and errors[0].startswith("scope_session: TimeoutError")


async def _noop() -> None:
    return None


def test_air_pack_refuses_a_clip_whose_audio_is_invalid(tmp_path) -> None:
    import importlib.util as iu

    path = REPO_ROOT / "scripts" / "ic7300_capture" / "air_pack.py"
    spec = iu.spec_from_file_location("ic7300_air_pack_t", path)
    mod = iu.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    manifest = tmp_path / "x.manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "clip": "ft8",
                "audio": {"valid": False, "callback_status": {"input overflow": 2}},
            }
        )
    )
    with pytest.raises(SystemExit, match="invalid"):
        mod.pack(manifest, tmp_path / "out", kind="hf_master")
