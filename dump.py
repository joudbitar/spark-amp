"""Read everything the amp will tell us and save it to dumps/<time>.json. Read-only."""
import asyncio
import json
import pathlib
import sys
import time

import proto
from client import Spark

events = []


async def main():
    s = Spark(on_event=lambda m: events.append(m), log=lambda *a: print(*a, flush=True))
    await s.connect()
    out = {"info": await s.info(), "live": None, "hw": {}, "extra": {}}
    try:
        out["live"] = await s.preset(None)
    except asyncio.TimeoutError:
        out["live"] = "timeout"
    for n in range(8):
        try:
            out["hw"][n] = await s.preset(n)
        except asyncio.TimeoutError:
            out["hw"][n] = "timeout"
    for key, m in [("checksums8", proto.m_get_checksums8()), ("looper_config", proto.m_get_looper_cfg()),
                   ("looper_status", proto.m_get_looper())]:
        try:
            out["extra"][key] = await s.request(m)
        except asyncio.TimeoutError:
            out["extra"][key] = "timeout"
    await asyncio.sleep(1)
    out["unsolicited"] = [e for e in events if e.get("type") not in ("preset",)]
    await s.close()
    d = pathlib.Path(__file__).parent / "dumps"
    d.mkdir(exist_ok=True)
    path = d / (time.strftime("%Y%m%d-%H%M%S") + ".json")
    path.write_text(json.dumps(out, indent=1, default=str))
    print("saved", path)


asyncio.run(main())
