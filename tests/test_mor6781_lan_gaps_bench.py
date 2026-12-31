"""MOR-6781 bench, never merged: silence that LAN playout adds to a G7250-shaped stream.

The test always fails on purpose: its message is the table.
"""

from collections import Counter
from random import Random

import pytest
from test_lan_rx_playout import LanAudioFake

from rigplane.audio import AudioStream
from rigplane.core.types import AudioCodec
from rigplane.testing.timing import VirtualClock, virtual_clock

SECONDS = 40  # the first ten are start-up and are not counted


@virtual_clock
async def test_silence_added_to_a_g7250_shaped_stream(clock: VirtualClock) -> None:
    rows = ["block ms | jitter ms | zero runs in 30 s | zeros % | lengths (samples: runs)"]
    for pace in (0.020, 0.064 / 3, 0.0216, 0.0220, 0.0226):
        for jitter in (0.0, 0.004):
            random, origin = Random(1), clock.now
            fake = LanAudioFake(clock)
            fake.stream = AudioStream(
                fake.transport, rx_codec=AudioCodec.PCM_1CH_16BIT
            )
            await fake.stream.start_rx(fake.record)
            try:
                for block in range(round(SECONDS / pace)):
                    at = origin + block * pace + random.random() * jitter
                    await clock.elapse(max(0.0, at - clock.now))
                    fake.send_unflagged(2 * block, 1364)
                    fake.send_unflagged(2 * block + 1, 556)
            finally:
                await fake.stream.stop_rx()
            heard = [p for at, p in fake.output if at - origin >= 10]
            runs, open_run = Counter(), 0
            for packet in heard:
                if packet.concealed:
                    open_run += len(packet.data) // 2
                elif open_run:
                    runs[open_run] += 1
                    open_run = 0
            total = sum(len(p.data) // 2 for p in heard)
            zeros = sum(length * n for length, n in runs.items())
            rows.append(
                f"{pace * 1000:.2f} | {jitter * 1000:.0f} | {runs.total()}"
                f" | {100 * zeros / total:.2f} | {dict(runs.most_common(4))}"
            )
    pytest.fail("LANGAPS\n" + "\n".join("LANGAPS " + row for row in rows))
