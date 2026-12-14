from dataclasses import replace

import pytest

from rigplane.scope.hub import ScopeHub
from rigplane.scope.models import (
    Coverage,
    GrantedView,
    NativeFrame,
    SourceCapabilities,
    Subscription,
    View,
)
from rigplane.web.protocol import decode_scope_frame_v2, encode_scope_frame_v2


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
