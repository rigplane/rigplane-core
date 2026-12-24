"""Pictures only: the repo's memory fake answering like an IC-705/IC-7300 or an FTX-1.

COMMANDED=1: no VFO/memory report, only Core's commanded leaves after a recall.
"""
import asyncio, os, sys
from dataclasses import replace
from pathlib import Path
R = Path(sys.argv.pop(1)); sys.path.insert(0, str(R / "tests" / "e2e"))
import memory_journey_web_server as m
from rigplane.core.state_pipeline_contracts import FieldPath
class AnyModel(tuple):
    def __contains__(self, x): return True
m.MODELS = AnyModel(("any",))
NAMES = {(0, 2): "Harbour Net", (0, 5): "Lake Ferry"}
R0 = m.MemoryJourneyRadio
read = R0.read_memory_entries
async def named(self, group, channels):
    return [e if e.empty or e.unreadable else replace(e, name=NAMES.get((e.group, e.channel), "")) for e in await read(self, group, channels)]
R0.read_memory_entries = named
base = R0.baseline_observations
def observations(self):
    out = []
    memory = self._tuning_source is m.TuningSource.MEMORY
    for o in base(self):
        name = str(o.path).rsplit(".", 1)[-1]
        if name not in ("tuning_source", "memory_channel"):
            out.append(o); continue
        if not os.environ.get("COMMANDED"):
            out.append(o)
            if name == "memory_channel" and memory:
                out.append(replace(o, path=FieldPath.global_("vfo", "memory_channel_name"), value=NAMES.get(self._selected_memory)))
            continue
        if name == "tuning_source":
            out.append(replace(o, path=FieldPath.global_("vfo", "last_commanded_source"), value="memory" if memory else "vfo"))
        else:
            for leaf, i in (("last_recalled_group", 0), ("last_recalled_channel", 1)):
                out.append(replace(o, path=FieldPath.global_("vfo", leaf), value=self._selected_memory[i] if memory else None))
    return tuple(out)
R0.baseline_observations = observations
if os.environ.get("RETURN_PARTIAL"):
    from rigplane.core.exceptions import VfoNotRestoredError
    switch = R0.set_memory_mode
    async def set_memory_mode(self, channel, group=None):
        await switch(self, channel, group)
        if channel is m.TuningSource.VFO:
            raise VfoNotRestoredError("simulated: the radio refused the tone")
    R0.set_memory_mode = set_memory_mode
asyncio.run(m.run())
