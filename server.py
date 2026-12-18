"""Spark 2 bridge: holds the Bluetooth link and serves an HTTP API + the page.

Runs inside ~/Applications/SparkBridge.app so macOS grants it Bluetooth.
  SPARK_IDLE_MIN  minutes with no request before it exits (default 25; 0 = never)
Usage: server.py [port]
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import sys
import time

from aiohttp import web

import proto
from client import Spark
from looper import Looper, LooperError

HERE = pathlib.Path(__file__).parent
CATALOG = json.loads((HERE / "catalog.json").read_text())["effects"]
SLOTS = ["gate", "comp", "drive", "amp", "mod", "delay", "reverb"]
SLOT_WORDS = {"gate": 0, "noise": 0, "noisegate": 0, "comp": 1, "compressor": 1, "wah": 1, "drive": 2,
              "pedal": 2, "amp": 3, "mod": 4, "modulation": 4, "eq": 4, "delay": 5, "reverb": 6, "verb": 6}
IDLE_EXIT = float(os.environ.get("SPARK_IDLE_MIN", "25")) * 60

RELEASED_FLAG = HERE / ".released"   # present = leave the amp alone so the phone app can connect

state = {"connected": False, "error": None, "info": {}, "hw_slot": None, "live": None,
         "presets": {}, "tuner": {"on": False, "note": None, "offset": None}, "looper": {}, "updated": None,
         "released": RELEASED_FLAG.exists()}
subscribers: set[asyncio.Queue] = set()
log_lines: list[str] = []
last_hit = time.monotonic()
amp: Spark | None = None


class LevelHooks:
    """Lets the looper set the amp model's Volume while a layer records."""
    async def amp_volume(self):
        ped = state["live"]["pedals"][3]
        idx = find_param(ped["name"], "volume")
        return ped["params"][idx]

    async def set_amp_volume(self, v):
        if not (amp and amp.connected and state["live"]):
            return
        ped = state["live"]["pedals"][3]
        await do_param(3, ped["name"], find_param(ped["name"], "volume"), max(0.0, min(1.0, float(v))))
        push({"type": "state"})


looper: Looper | None = None


def say(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    log_lines.append(line)
    del log_lines[:-200]


def key(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def effect_info(name):
    c = CATALOG.get(name, {})
    return {"display": c.get("display", name), "slot_kind": c.get("slot"), "params": c.get("params", []),
            "discrete": c.get("discrete", {}), "based_on": c.get("based_on")}


def enrich(p):
    if not isinstance(p, dict) or "pedals" not in p:
        return p
    out = dict(p)
    peds = []
    for i, ped in enumerate(p["pedals"]):
        inf = effect_info(ped["name"])
        names = inf["params"]
        params = []
        for j, v in enumerate(ped["params"]):
            label = names[j] if j < len(names) else f"P{j}"
            d = inf["discrete"].get(str(j))
            item = {"index": j, "name": label, "value": v, "display": round(v * 10, 1)}
            if d and d.get("values") and d.get("labels"):
                pairs = list(zip(d["values"], d["labels"]))
                item["choice"] = min(pairs, key=lambda x: abs(x[0] - v))[1]
                item["choices"] = [lab for _, lab in pairs]
            params.append(item)
        peds.append({"slot": SLOTS[i] if i < 7 else str(i), "name": ped["name"], "display": inf["display"],
                     "based_on": inf["based_on"], "on": ped["on"], "params": params})
    out["pedals"] = peds
    return out


def push(event):
    for q in list(subscribers):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


# ---------- amp events ----------

def on_amp(m):
    t = m.get("type")
    live = state["live"]
    if t == "param" and live:
        for ped in live["pedals"]:
            if ped["name"] == m["effect"]:
                while len(ped["params"]) <= m["index"]:
                    ped["params"].append(0.0)
                ped["params"][m["index"]] = m["value"]
        push({"type": "knob", **{k: m[k] for k in ("effect", "index", "value")}})
    elif t == "toggle" and live:
        for ped in live["pedals"]:
            if ped["name"] == m["effect"]:
                ped["on"] = m["on"]
        push({"type": "toggle", "effect": m["effect"], "on": m["on"]})
    elif t == "hw_preset" and m.get("_cmd") == 3 and m.get("_sub") == 0x38:
        state["hw_slot"] = m["slot"]
        asyncio.get_event_loop().create_task(refresh_live())
    elif t in ("swap",):
        asyncio.get_event_loop().create_task(refresh_live())
    elif t == "stored":
        asyncio.get_event_loop().create_task(refresh_slot(m["slot"]))
    elif t == "tuner":
        state["tuner"].update(note=m["note"], offset=m["offset"])
        push({"type": "tuner", "note": m["note"], "offset": m["offset"]})
        return
    elif t == "tuner_on":
        state["tuner"]["on"] = m["on"]
    elif t == "status":
        state["info"]["status"] = m["raw"]
        return
    elif t in ("looper_config", "looper_status", "looper_event", "measure"):
        if looper:
            looper.on_amp(m)
        if t == "measure":
            return
    if t not in ("ack", "preset", "status"):
        say("amp:", json.dumps({k: v for k, v in m.items() if not k.startswith("_")})[:200])


async def refresh_live():
    try:
        state["live"] = await amp.preset(None)
        state["hw_slot"] = (await amp.request(proto.m_get_hw_preset()))["slot"]
        state["updated"] = time.time()
        push({"type": "state"})
    except Exception as e:
        say("refresh live failed", e)


async def refresh_slot(n):
    try:
        state["presets"][n] = await amp.preset(n)
        push({"type": "state"})
    except Exception as e:
        say("refresh slot failed", n, e)


async def refresh_all():
    info = await amp.info()
    state["info"] = {"name": (info.get("name") or {}).get("name"), "serial": (info.get("serial") or {}).get("serial"),
                     "firmware": (info.get("firmware") or {}).get("version"), "status": (info.get("status") or {}).get("raw"),
                     "address": amp.address}
    state["hw_slot"] = (info.get("hw_preset") or {}).get("slot")
    for n in range(8):
        try:
            state["presets"][n] = await amp.preset(n)
        except asyncio.TimeoutError:
            pass
    state["live"] = await amp.preset(None)
    looper.amp = amp
    await looper.refresh()
    state["updated"] = time.time()
    push({"type": "state"})


async def link_loop(app):
    global amp
    while True:
        if state["released"]:
            if amp and amp.connected:
                await amp.close()
            state["connected"], state["error"] = False, "released for the phone app"
            await asyncio.sleep(1)
            continue
        try:
            if not (amp and amp.connected):
                state["connected"] = False
                amp = Spark(on_event=on_amp, log=lambda *a: a and a[0] != "rx" and say(*a))
                await amp.connect()
                state["connected"], state["error"] = True, None
                await refresh_all()
                say("ready:", state["info"].get("name"), "fw", state["info"].get("firmware"))
            await asyncio.sleep(2)
        except Exception as e:
            state["connected"], state["error"] = False, str(e)
            say("link:", e)
            await asyncio.sleep(5)


async def idle_watch(app):
    if IDLE_EXIT <= 0:
        return
    while True:
        await asyncio.sleep(30)
        if time.monotonic() - last_hit > IDLE_EXIT:
            say("idle, exiting")
            if amp:
                await amp.close()
            os._exit(0)


async def start_bg(app):
    global looper
    looper = Looper(say, push, LevelHooks())
    app["link"] = asyncio.create_task(link_loop(app))
    app["idle"] = asyncio.create_task(idle_watch(app))


# ---------- resolving names ----------

def need_amp():
    if not (amp and amp.connected and state["live"]):
        raise web.HTTPServiceUnavailable(text=json.dumps({"error": state["error"] or "amp not connected yet"}),
                                         content_type="application/json")


def find_slot(target) -> int:
    """slot word, index 0-6, or the technical/display name of the effect in the live preset."""
    if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
        return int(target)
    k = key(str(target))
    if k in SLOT_WORDS:
        return SLOT_WORDS[k]
    for i, ped in enumerate(state["live"]["pedals"]):
        if key(ped["name"]) == k or key(effect_info(ped["name"])["display"]) == k:
            return i
    raise web.HTTPBadRequest(text=json.dumps({"error": f"no slot or live effect called {target!r}"}),
                             content_type="application/json")


def find_effect(name) -> str:
    k = key(name)
    if name in CATALOG:
        return name
    for tech, c in CATALOG.items():
        if key(tech) == k or key(c.get("display", "")) == k:
            return tech
    hits = [t for t, c in CATALOG.items() if k and (k in key(t) or k in key(c.get("display", "")))]
    if len(hits) == 1:
        return hits[0]
    if not hits and re.fullmatch(r"[A-Za-z0-9.]+", name):
        return name  # unknown to the catalog; pass through as a technical name
    raise web.HTTPBadRequest(text=json.dumps({"error": f"effect {name!r} unknown or ambiguous", "matches": hits}),
                             content_type="application/json")


def find_param(effect, p) -> int:
    if isinstance(p, int) or (isinstance(p, str) and p.isdigit()):
        return int(p)
    names = [key(x) for x in effect_info(effect)["params"]]
    k = key(str(p))
    aliases = {"mid": "middle", "vol": "volume", "level": "level", "master": "volume", "time": "delaytime"}
    for cand in (k, aliases.get(k, k)):
        if cand in names:
            return names.index(cand)
    hits = [i for i, n in enumerate(names) if k and k in n]
    if len(hits) == 1:
        return hits[0]
    raise web.HTTPBadRequest(text=json.dumps({"error": f"{effect} has no param {p!r}",
                                              "params": effect_info(effect)["params"]}), content_type="application/json")


def to_value(effect, idx, body) -> float:
    if "choice" in body:
        d = effect_info(effect)["discrete"].get(str(idx))
        if d:
            pairs = list(zip(d["values"], d["labels"]))
            k = key(body["choice"])
            hit = [v for v, lab in pairs if key(lab) == k] or [v for v, lab in pairs if k in key(lab)]
            if hit:
                return hit[0]
        raise web.HTTPBadRequest(text=json.dumps({"error": f"no choice {body['choice']!r}"}), content_type="application/json")
    if "display" in body:
        return max(0.0, min(1.0, float(body["display"]) / 10))
    return max(0.0, min(1.0, float(body["value"])))


# ---------- actions ----------

async def do_param(slot, effect, idx, val):
    await amp.primed(proto.m_param(effect, idx, val))
    ped = state["live"]["pedals"][slot]
    while len(ped["params"]) <= idx:
        ped["params"].append(0.0)
    ped["params"][idx] = round(val, 4)


async def do_toggle(slot, on):
    ped = state["live"]["pedals"][slot]
    ok = await amp.send(proto.m_toggle(ped["name"], on))
    ped["on"] = on
    return ok


async def do_swap(slot, new):
    old = state["live"]["pedals"][slot]["name"]
    if old == new:
        return True
    ok = await amp.primed(proto.m_swap(old, new), ack=True)
    await asyncio.sleep(0.25)
    state["live"] = await amp.preset(None)
    return ok and state["live"]["pedals"][slot]["name"] == new


async def apply_tone(tone):
    """tone: {"pedals": [...7 of {name,on,params}]} or {"amp": {"effect":..., "on":..., "params": {...}}, ...}"""
    steps = []
    if "pedals" in tone:
        want = {i: {"effect": p["name"], "on": p.get("on", True), "params": p.get("params", [])}
                for i, p in enumerate(tone["pedals"][:7])}
    else:
        want = {find_slot(k): v for k, v in tone.items() if k not in ("name", "description")}
    for i in sorted(want):
        w = want[i]
        if w.get("effect"):
            new = find_effect(w["effect"])
            ok = await do_swap(i, new)
            steps.append(f"{SLOTS[i]}: {new}" + ("" if ok else " (swap NOT confirmed)"))
        eff = state["live"]["pedals"][i]["name"]
        params = w.get("params") or {}
        items = enumerate(params) if isinstance(params, list) else params.items()
        for p, v in items:
            idx = find_param(eff, p)
            if isinstance(v, str):
                val = to_value(eff, idx, {"choice": v})
            else:
                val = float(v)
                # slot-keyed tone files are always 0-10 (so 0.5 means 0.5, not 5);
                # the "pedals" list form carries the amp's raw 0-1 values
                val = val if "pedals" in tone else val / 10
            await do_param(i, eff, idx, val)
        if "on" in w and w["on"] is not None and w["on"] != state["live"]["pedals"][i]["on"]:
            await do_toggle(i, bool(w["on"]))
    await asyncio.sleep(0.3)
    state["live"] = await amp.preset(None)
    push({"type": "state"})
    return steps


# ---------- HTTP ----------

@web.middleware
async def touch(request, handler):
    global last_hit
    if not request.path.startswith("/api/events"):
        last_hit = time.monotonic()
    return await handler(request)


def ok(**kw):
    return web.json_response({"ok": True, **kw})


async def body(r):
    try:
        return await r.json()
    except Exception:
        return {}


async def get_state(r):
    out = dict(state)
    out["live"] = enrich(state["live"])
    out["presets"] = {str(k + 1): enrich(v) for k, v in state["presets"].items()}
    out["hw_slot"] = None if state["hw_slot"] is None else state["hw_slot"] + 1
    out["looper"] = looper.view() if looper else {}
    return web.json_response(out)


async def get_catalog(r):
    return web.json_response({"slots": SLOTS, "effects": CATALOG})


async def post_preset(r):
    need_amp()
    b = await body(r)
    n = int(b["slot"]) - 1
    if not 0 <= n <= 7:
        raise web.HTTPBadRequest(text="slot is 1-8")
    acked = await amp.send(proto.m_set_hw_preset(n))
    await asyncio.sleep(0.3)
    await refresh_live()
    return ok(acked=acked, slot=n + 1, name=state["live"]["name"])


async def post_release(r):
    """{"on": true} drops the Bluetooth link and stays off it (even across restarts) so the
    Spark phone app can connect. {"on": false} takes the amp back."""
    b = await body(r)
    on = bool(b.get("on", True))
    state["released"] = on
    if on:
        RELEASED_FLAG.touch()
        if amp and amp.connected:
            await amp.close()
        state["connected"], state["error"] = False, "released for the phone app"
        say("released the amp for the phone app")
    else:
        RELEASED_FLAG.unlink(missing_ok=True)
        state["error"] = None
        say("taking the amp back")
    push({"type": "state"})
    return ok(released=on)


async def post_save(r):
    """Store the live tone into hardware slot 1-8: a full 01 01 preset aimed at that slot,
    sent block by block (see client.send_blocks). {"slot": 3, "name": "optional"}"""
    import uuid
    need_amp()
    b = await body(r)
    n = int(b["slot"]) - 1
    if not 0 <= n <= 7:
        raise web.HTTPBadRequest(text="slot is 1-8")
    live = await amp.preset(None)
    p = {"uuid": str(uuid.uuid4()).upper(), "name": b.get("name") or live["name"],
         "version": live.get("version", "0.7"), "description": live.get("description", ""),
         "icon": live.get("icon", "icon.png"), "bpm": live.get("bpm", 120.0), "pedals": live["pedals"]}
    acks = await amp.send_blocks((0x01, 0x01, proto.preset_payload(p, target=n)))
    await asyncio.sleep(0.5)
    await refresh_slot(n)
    saved = state["presets"].get(n) or {}
    return ok(slot=n + 1, name=saved.get("name"), acks=acks, confirmed=saved.get("uuid") == p["uuid"])


async def post_param(r):
    need_amp()
    b = await body(r)
    slot = find_slot(b.get("slot", b.get("effect")))
    eff = state["live"]["pedals"][slot]["name"]
    idx = find_param(eff, b.get("param", 0))
    if "delta" in b:
        cur = state["live"]["pedals"][slot]["params"][idx]
        val = max(0.0, min(1.0, cur + float(b["delta"]) / 10))
    else:
        val = to_value(eff, idx, b)
    await do_param(slot, eff, idx, val)
    push({"type": "state"})
    return ok(effect=eff, param=effect_info(eff)["params"][idx] if idx < len(effect_info(eff)["params"]) else idx,
              value=round(val, 4), display=round(val * 10, 1))


async def post_toggle(r):
    need_amp()
    b = await body(r)
    slot = find_slot(b.get("slot", b.get("effect")))
    on = b.get("on")
    if on is None:
        on = not state["live"]["pedals"][slot]["on"]
    acked = await do_toggle(slot, bool(on))
    push({"type": "state"})
    return ok(acked=acked, effect=state["live"]["pedals"][slot]["name"], on=bool(on))


async def post_swap(r):
    need_amp()
    b = await body(r)
    new = find_effect(b["to"])
    slot = find_slot(b["slot"]) if "slot" in b else SLOTS.index(CATALOG.get(new, {}).get("slot", "amp"))
    confirmed = await do_swap(slot, new)
    push({"type": "state"})
    return ok(slot=SLOTS[slot], effect=new, confirmed=confirmed)


async def post_tone(r):
    need_amp()
    b = await body(r)
    steps = await apply_tone(b)
    return ok(steps=steps, live=enrich(state["live"]))


async def post_load_slot_tone(r):
    """Copy a stored slot's tone onto the live preset (useful to compare without switching)."""
    need_amp()
    b = await body(r)
    p = state["presets"][int(b["slot"]) - 1]
    steps = await apply_tone({"pedals": p["pedals"]})
    return ok(steps=steps)


async def post_tuner(r):
    need_amp()
    b = await body(r)
    on = bool(b.get("on", not state["tuner"]["on"]))
    acked = await amp.send(proto.m_tuner(on))
    state["tuner"]["on"] = on
    return ok(acked=acked, on=on)


def looper_errors(f):
    async def wrap(r):
        try:
            return await f(r)
        except LooperError as e:
            raise web.HTTPBadRequest(text=json.dumps({"error": str(e)}), content_type="application/json")
    return wrap


async def get_looper(r):
    return web.json_response(looper.view())


@looper_errors
async def post_looper(r):
    """{"cmd": record|playstop|play|stop|dub|enddub|finish|cancel|undo|redo|delete} or {"raw": <proto.LOOPER name>}."""
    need_amp()
    b = await body(r)
    looper.amp = amp
    if "raw" in b:
        if b["raw"] not in proto.LOOPER:
            raise LooperError(f"raw is one of {sorted(proto.LOOPER)}")
        acked = await amp.send(proto.m_looper(proto.LOOPER[b["raw"]]))
        return ok(acked=acked, looper=looper.view())
    phase = await looper.command(b.get("cmd", "record"))
    return ok(acked=True, phase=phase, looper=looper.view())


@looper_errors
async def post_looper_config(r):
    need_amp()
    looper.amp = amp
    acked = await looper.set_config(await body(r))
    return ok(acked=acked, looper=looper.view())


@looper_errors
async def post_looper_level(r):
    b = await body(r)
    await looper.set_level(b.get("level"))
    return ok(looper=looper.view())


@looper_errors
async def post_looper_setup(r):
    """{"save": name, "preset": true} | {"load": name} | {"delete": name}"""
    b = await body(r)
    if "save" in b:
        slot = (state["hw_slot"] + 1) if b.get("preset") and state["hw_slot"] is not None else None
        return ok(setup=looper.save_setup(b["save"], slot), looper=looper.view())
    if "delete" in b:
        looper.delete_setup(b["delete"])
        return ok(looper=looper.view())
    need_amp()
    looper.amp = amp
    x = looper.find_setup(b["load"])
    if x.get("preset") and state["hw_slot"] != x["preset"] - 1:
        await amp.send(proto.m_set_hw_preset(x["preset"] - 1))
        await asyncio.sleep(0.4)
        await refresh_live()
    await looper.set_config({k: x[k] for k in ("bpm", "bars", "feel", "click") if k in x})
    await looper.set_level(x.get("level"))
    return ok(setup=x, looper=looper.view())


async def post_refresh(r):
    need_amp()
    await refresh_all()
    return ok()


async def post_raw(r):
    """Debug: send any message. {"cmd":1,"sub":4,"hex":"..."} with optional "prime": true."""
    need_amp()
    b = await body(r)
    m = (int(b["cmd"]), int(b["sub"]), bytes.fromhex(b.get("hex", "")))
    if b.get("blocks"):
        res = await amp.send_blocks(m)
    elif b.get("prime"):
        res = await amp.primed(m, ack=True)
    elif m[0] == 2:
        res = await amp.request(m)
    else:
        res = await amp.send(m)
    return ok(result=res)


async def get_log(r):
    return web.json_response(log_lines[-100:])


async def get_events(r):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(r)
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    subscribers.add(q)
    try:
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), 20)
                await resp.write(f"data: {json.dumps(ev)}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        subscribers.discard(q)
    return resp


async def healthz(r):
    return web.json_response({"connected": state["connected"], "error": state["error"]})


async def index(r):
    return web.FileResponse(HERE / "web" / "index.html", headers={"Cache-Control": "no-cache"})


def make_app():
    app = web.Application(middlewares=[touch])
    app.on_startup.append(start_bg)
    for m, p, h in [("GET", "/", index), ("GET", "/healthz", healthz), ("GET", "/api/state", get_state),
                    ("GET", "/api/catalog", get_catalog), ("GET", "/api/events", get_events), ("GET", "/api/log", get_log),
                    ("POST", "/api/preset", post_preset), ("POST", "/api/save", post_save), ("POST", "/api/release", post_release),("POST", "/api/param", post_param),
                    ("POST", "/api/toggle", post_toggle), ("POST", "/api/swap", post_swap),
                    ("POST", "/api/tone", post_tone), ("POST", "/api/copy-slot", post_load_slot_tone),
                    ("POST", "/api/tuner", post_tuner), ("POST", "/api/looper", post_looper),
                    ("GET", "/api/looper", get_looper), ("POST", "/api/looper/config", post_looper_config),
                    ("POST", "/api/looper/level", post_looper_level), ("POST", "/api/looper/setup", post_looper_setup),
                    ("POST", "/api/refresh", post_refresh), ("POST", "/api/raw", post_raw)]:
        app.router.add_route(m, p, h)
    return app


def main():
    port = int(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORT", "5197"))
    say("bridge on", port, f"idle exit {IDLE_EXIT / 60:g} min" if IDLE_EXIT > 0 else "no idle exit")
    web.run_app(make_app(), host="127.0.0.1", port=port, print=None)


if __name__ == "__main__":
    main()
