import asyncio
import runpy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from rigplane.audio import fft_scope
from rigplane.audio.scope_source import AudioFftSource, AudioPassband
from rigplane.profiles import resolve_radio_profile
from rigplane.runtime.radio_scope_source import RadioScopeSource
from rigplane.scope import ScopeFrame
from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import (
    Coverage,
    GrantedView,
    NativeFrame,
    SourceCapabilities,
    Subscription,
    View,
)
from rigplane.sdr.fake import FakeIqSource
from rigplane.sdr.scope_source import IqFftSource
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_frame_v2

from tests.scope.test_audio_scope_source import Tap
from tests.scope.test_radio_scope_source import Writer


REFERENCE_DECODE = runpy.run_path(
    str(Path(__file__).parents[1] / "fixtures/scope-wire/reference_decoder.py")
)["decode"]


@pytest.mark.parametrize("kind", ["iq_fft", "upper", "lower", "both"])
async def test_real_fft_source_levels_reach_only_ext_subscriptions(
    kind, virtual_clock, monkeypatch
):
    monkeypatch.setattr(fft_scope, "time", SimpleNamespace(monotonic=virtual_clock))
    await virtual_clock.elapse(1)
    view = View(14_098_000, 14_102_000)
    if kind == "iq_fft":
        provider = FakeIqSource(
            center_freq_hz=14_100_000,
            sample_rate_hz=48_000,
            tones=[(1500, -6)],
        )
        source = IqFftSource(provider, start_worker=False)
    else:
        low, high = {
            "upper": (300, 2700),
            "lower": (-2700, -300),
            "both": (-1800, 1800),
        }[kind]
        tap = Tap()
        source = AudioFftSource(tap, lambda: AudioPassband(14_100_000, low, high, kind))
    native = []
    source.on_frame(native.append)
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register(source.kind, source)
    request = Subscription(source.kind, None, view, 64, 20)
    legacy = await hub.subscribe(request)
    extended = None
    try:
        extended = await hub.subscribe(replace(request, features=("ext",)))
        if kind == "iq_fft":
            provider.pump(1)
            source.producer.process_pending()
        else:
            samples = np.sin(2 * np.pi * 1500 * np.arange(4096) / 48000)
            assert tap.callback is not None
            tap.callback((samples * 16000).astype("<i2").tobytes())
        old_wire = await asyncio.wait_for(legacy.receive(), timeout=1)
        new_wire = await asyncio.wait_for(extended.receive(), timeout=1)
        old_frame = REFERENCE_DECODE(old_wire)
        new_frame = REFERENCE_DECODE(new_wire)
        assert len(native) == 1
        assert native[0].level_max == 160
        assert "levels" not in old_frame
        assert old_wire[2] == 2
        assert new_wire[2] == 10
        assert new_frame["levels"] == {
            "level_max": 160,
            "db_floor": pytest.approx(native[0].db_floor),
            "db_per_step": pytest.approx(native[0].db_per_pixel),
        }
        assert new_frame["pixels"] is not None
        assert old_frame == {k: v for k, v in new_frame.items() if k != "levels"}
        assert old_wire == encode_scope_frame_v2(
            replace(decode_scope_frame_v2(new_wire), levels=None)
        )
    finally:
        if extended is not None:
            await extended.close()
        await legacy.close()


async def test_real_radio_source_keeps_relative_wire_bytes_with_ext():
    source = RadioScopeSource(resolve_radio_profile(model="ic7300"), Writer())
    native = []
    source.on_frame(native.append)
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    hub.register("radio", source)
    request = Subscription("radio", 0, View(14_090_000, 14_110_000), 64, 20)
    legacy = await hub.subscribe(request)
    extended = None
    try:
        extended = await hub.subscribe(replace(request, features=("ext",)))
        source.feed_frame(
            ScopeFrame(0, 0, 14_090_000, 14_110_000, bytes(range(160)), False)
        )
        old_wire = await asyncio.wait_for(legacy.receive(), timeout=1)
        new_wire = await asyncio.wait_for(extended.receive(), timeout=1)
        assert len(native) == 1 and native[0].level_max is None
        assert old_wire == new_wire
        assert "levels" not in REFERENCE_DECODE(new_wire)
    finally:
        if extended is not None:
            await extended.close()
        await legacy.close()


class Source:
    kind = "audio_fft"

    def capabilities(self):
        return SourceCapabilities((None,), ("fixed",), (), 4, 30, "native")

    def resolve_view(self, view, receiver=None):
        return view

    def coverage_for(self, view, receiver=None):
        return Coverage(0, 4)

    async def set_view(self, view, receiver=None, *, apply_width=True):
        return GrantedView(view, self.coverage_for(view, receiver))

    async def start(self):
        pass

    async def stop(self, *, release=True):
        pass

    def on_frame(self, callback):
        self.emit = callback
        return lambda: None


@pytest.mark.asyncio
async def test_levels_are_negotiated_per_subscription():
    hub = ScopeHub(encoder=encode_scope_frame_v2)
    source = Source()
    hub.register("audio_fft", source)
    request = Subscription("audio_fft", None, View(0, 4), 4, 10)
    legacy = await hub.subscribe(request)
    extended = await hub.subscribe(replace(request, features=("ext",)))
    source.emit(
        NativeFrame(
            None,
            Coverage(0, 4),
            bytes(4),
            db_per_pixel=0.5,
            db_floor=-120,
            level_max=160,
        )
    )
    old_frame = decode_scope_frame_v2(await legacy.receive())
    new_frame = decode_scope_frame_v2(await extended.receive())
    assert old_frame.levels is None
    assert new_frame.levels.level_max == 160
    assert new_frame.device_id is None
    await legacy.close()
    await extended.close()
