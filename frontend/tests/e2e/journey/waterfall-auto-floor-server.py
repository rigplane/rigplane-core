"""Panorama journey harness with deterministic scope levels and REF readback."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "tests" / "e2e"))
import panorama_web_server as harness  # noqa: E402

from rigplane.core.types import bcd_encode  # noqa: E402
from rigplane.commands import parse_civ_frame, parse_scope_ref_response  # noqa: E402
from rigplane_testkit.icom.simulator import MockIcomRadio  # noqa: E402


class WaterfallSimulator(harness.PanoramaSimulator):
    ref = b"\x05\x00\x00"
    ref_db = 5.0

    def _dispatch_scope_reply(self, payload: bytes, from_addr: int) -> bytes | None:
        if payload[:1] != b"\x19":
            return super()._dispatch_scope_reply(payload, from_addr)
        if len(payload) in (1, 2):
            return self._civ_frame(
                from_addr, self._radio_addr, 0x27, data=payload + self.ref
            )
        if len(payload) in (4, 5):
            frame = parse_civ_frame(
                self._civ_frame(from_addr, self._radio_addr, 0x27, data=payload)
            )
            _, self.ref_db = parse_scope_ref_response(frame)
            self.ref = payload[-3:]
            return self._civ_ack(from_addr, self._radio_addr)
        return self._civ_nak(from_addr, self._radio_addr)

    def pump_scope_stream(self) -> int:
        center = bcd_encode(self._scope_wave_center_hz())
        span = bcd_encode(self.profile.scope_span_presets_hz[self.span_index])
        floor = max(0, round(25 + self.ref_db))
        for receiver, templates in self._scope_templates.items():
            ripple = 8 * ((self._scope_template_index[receiver] // 3) % 2)
            shaped = []
            for template in templates:
                pixels = bytearray([floor] * (len(template) - 22))
                start, end = len(pixels) // 10, len(pixels) // 5
                pixels[start:end] = bytes([floor + ripple]) * (end - start)
                middle = len(pixels) // 2
                pixels[middle - 2 : middle + 3] = bytes([70] * 5)
                shaped.append(
                    template[:9] + b"\x00" + center + span + b"\x00" + pixels + template[-1:]
                )
            self._scope_templates[receiver] = shaped
        return MockIcomRadio.pump_scope_stream(self)


if __name__ == "__main__":
    harness.PanoramaSimulator = WaterfallSimulator
    asyncio.run(harness.run())
