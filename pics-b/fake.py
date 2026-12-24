"""Throwaway wrapper: the repo's memory fake with any profile and stored channels."""
import asyncio, json, os, sys
from pathlib import Path
R = Path(sys.argv.pop(1)); sys.path.insert(0, str(R / "tests" / "e2e"))
import memory_journey_web_server as m
class AnyModel(tuple):
    def __contains__(self, x): return True
m.MODELS = AnyModel(("any",))
init = m.MemoryJourneyRadio.__init__
def patched(self, **kw):
    init(self, **kw)
    p = os.environ.get("CHANNELS")
    if p:
        for g, c, f, mode in json.load(open(p)): self._channels[(g, c)] = (f, mode)
m.MemoryJourneyRadio.__init__ = patched
if os.environ.get("SILENT"):  # like the IC-705/IC-7300 profiles: no VFO/memory state report
    base = m.MemoryJourneyRadio.baseline_observations
    m.MemoryJourneyRadio.baseline_observations = lambda self: tuple(
        o for o in base(self) if not any(k in str(o.path) for k in ("tuning_source", "memory_channel")))
# Picture runs only: make Store answer like the refused or slow radio.
refuse, slow = os.environ.get("STORE_REFUSE"), float(os.environ.get("WRITE_SLOW", "0"))
if refuse or slow:
    from rigplane.core.exceptions import MemoryStoreRejectedError
    store, clear = m.MemoryJourneyRadio.memory_write, m.MemoryJourneyRadio.memory_clear
    async def memory_write(self, channel=None, group=None):
        await asyncio.sleep(slow)
        if refuse:
            raise MemoryStoreRejectedError("radio refused", outcome={"restored": "restored", "left": "left_on_target", "half": "unknown"}[refuse])
        await store(self, channel, group)
    async def memory_clear(self, channel, group=None):
        await asyncio.sleep(slow)
        await clear(self, channel, group)
    m.MemoryJourneyRadio.memory_write = memory_write
    m.MemoryJourneyRadio.memory_clear = memory_clear
drop = os.environ.get("DROP")
if drop:  # Picture runs only: unplug the simulated radio when the file appears.
    serve = m.WebServer.serve_forever
    async def serve_forever(self, **kw):
        async def watch():
            while not os.path.exists(drop):
                await asyncio.sleep(0.1)
            await self._radio.disconnect()
            self._on_radio_state_change("connection_state", {"connected": False})
        task = asyncio.create_task(watch())
        await serve(self, **kw)
    m.WebServer.serve_forever = serve_forever
asyncio.run(m.run())
