"""Spark 2 looper: settings, a transport state machine, layer level and saved setups.

Wire facts (Ignitron source + tests on this amp, 2026-11-30):
  01 76  set config   [bpm (cc-prefixed >= 128), count 4=straight 3=shuffle, bars, free, click, ?, max_ms]
  02 76  read config  -> 03 76 same layout. The amp also sends 03 76 by itself after a preset switch,
                         because each preset carries its own BPM.
  01 75  command      02 count-in, 04 rec, 05 stop rec, 06 retry, 07 rec done, 08 play, 09 stop,
                      0a delete, 0b dub, 0c stop dub, 0d undo, 0e redo
  03 75  event        the same codes, sent when something happens on the amp (footswitch, auto end).
                      The amp does NOT echo commands we send, so we track the phase ourselves.
  02 78  read status  -> 03 78 [bpm, count, bars, layers, can_redo, ?]
  03 77  position     float 0..1 through the loop, about every 0.8 s while it plays.
With fixed bars the amp ends the first take on its own (07 then 08). Dubs run until 0c.
Count-in: send 02, wait one bar, send 04. The bridge does the waiting.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import time

import proto

HERE = pathlib.Path(__file__).parent
STORE = HERE / "looper.json"
BARS = [1, 2, 4, 8, 12, 16]
CODE = proto.LOOPER
NAME = {v: k for k, v in CODE.items()}
BEATS = 4
SEND_LAG = 0.03   # seconds from starting a BLE write to the amp acting on it (2 packets + radio)


class LooperError(Exception):
    pass


class Looper:
    def __init__(self, say, push, hooks):
        """hooks: object with async amp_volume() -> float|None and async set_amp_volume(v)."""
        self.say, self.push, self.hooks = say, push, hooks
        self.amp = None
        self.cfg = {"bpm": 120, "feel": "straight", "bars": 4, "free": False, "click": True, "x": False, "max_ms": 60000}
        self.layers, self.can_redo = 0, False
        self.phase = "empty"          # empty countin recording playing dubbing stopped
        self.since = time.time()      # when the phase began
        self.pos = None               # {"frac", "t"}
        self.loop_s = None            # loop length in seconds, measured from 03 77 when free
        self.restore = None           # amp volume to put back after a layer
        self.task = None
        store = self._load()
        self.level = store.get("level")      # 0-10 or None: amp volume while a layer records
        self.hold = store.get("hold", True)  # keep our tempo when a preset switch resets it
        self.want = store.get("want")        # last config chosen here

    # ---------- storage ----------
    def _load(self):
        try:
            return json.loads(STORE.read_text())
        except Exception:
            return {}

    def _save(self, **kw):
        d = self._load()
        d.update(kw)
        STORE.write_text(json.dumps(d, indent=1))

    def setups(self):
        return self._load().get("setups", [])

    # ---------- view ----------
    def bar_s(self, cfg=None):
        return BEATS * 60 / (cfg or self.cfg)["bpm"]

    def length_s(self, cfg=None):
        c = cfg or self.cfg
        return None if c["free"] else round(c["bars"] * self.bar_s(c), 3)

    def view(self):
        cfg = {k: v for k, v in self.cfg.items() if k != "x"}
        cfg["click_rec"] = self.cfg["x"]   # unnamed flag in 01 76; testing whether it keeps the click on while recording
        return {"cfg": cfg, "phase": self.phase, "since": self.since,
                "layers": self.layers, "can_redo": self.can_redo, "pos": self.pos,
                "length_s": self.length_s(), "loop_s": self.loop_s or self.length_s(), "bar_s": round(self.bar_s(), 4),
                "level": self.level, "hold": self.hold, "setups": self.setups(), "now": time.time()}

    def changed(self):
        self.push({"type": "looper", **self.view()})

    def set_phase(self, p, at=None):
        """at: wall time the amp got the command. We stamp before sending, because waiting for the
        ack made the page's count-in and record clock run late."""
        if p != self.phase:
            self.phase, self.since = p, at or time.time()
            if p in ("empty", "countin", "recording"):
                self.pos = None
            if p in ("empty",):
                self.loop_s = None

    # ---------- parsing amp messages ----------
    def on_amp(self, m):
        t = m.get("type")
        if t == "looper_config":
            self._cfg_from(m["raw"])
            if self.hold and self.want and self.layers == 0 and self.phase in ("empty", "stopped") and self._differs():
                asyncio.get_event_loop().create_task(self._reapply())
        elif t == "looper_status":
            self._status_from(m["raw"])
        elif t == "looper_event":
            self._code(m.get("code"))
            asyncio.get_event_loop().create_task(self.refresh_status(0.15))
        elif t == "measure":
            self._measure(m.get("value"))
            return
        self.changed()

    def _cfg_from(self, raw):
        try:
            bpm, count, bars, free, click, x = raw[:6]
            self.cfg.update(bpm=int(bpm), feel="shuffle" if count == 3 else "straight", bars=int(bars), free=bool(free),
                            click=bool(click), x=bool(x))
            if len(raw) > 6 and isinstance(raw[6], int) and raw[6] >= 1000:
                self.cfg["max_ms"] = raw[6]
        except Exception as e:
            self.say("looper cfg parse", raw, e)

    def _status_from(self, raw):
        try:
            self.layers, self.can_redo = int(raw[3]), bool(raw[4])
        except Exception as e:
            self.say("looper status parse", raw, e)
            return
        if self.layers == 0 and self.phase in ("playing", "stopped", "dubbing"):
            self.set_phase("empty")
        elif self.layers > 0 and self.phase == "empty":
            self.set_phase("stopped")

    def _measure(self, f):
        if not isinstance(f, (int, float)):
            return
        now = time.time()
        last = self.pos
        if last and f > last["frac"] and now - last["t"] < 3:
            est = (now - last["t"]) / (f - last["frac"])
            if 0.5 < est < 75:
                self.loop_s = est if self.loop_s is None else round(self.loop_s * 0.7 + est * 0.3, 3)
        self.pos = {"frac": f, "t": now}
        if self.phase in ("empty", "stopped") and self.layers and now - self.since > 1.5:
            self.set_phase("playing")
            self.changed()
        if not self.cfg["free"]:
            self.loop_s = self.length_s()
        self.push({"type": "loop_pos", "frac": f, "t": now, "loop_s": self.loop_s})

    def _code(self, c):
        n = NAME.get(c)
        self.say("looper event", n or c)
        if n == "countin":
            self.set_phase("countin")
        elif n in ("rec", "retry"):
            self.set_phase("recording")
        elif n == "done":
            self.layers = max(self.layers, 1)
            self.set_phase("stopped")
            self._restore_later()
        elif n == "play":
            if self.phase != "dubbing":
                self.set_phase("playing")
        elif n == "stop":
            self.set_phase("stopped" if self.layers else "empty")
            self._restore_later()
        elif n == "delete":
            self.layers, self.can_redo = 0, False
            self.set_phase("empty")
        elif n == "dub":
            self.set_phase("dubbing")
        elif n == "stopdub":
            self.set_phase("playing")
            self._restore_later()

    # ---------- talking to the amp ----------
    async def _send(self, name):
        ok = await self.amp.send(proto.m_looper(CODE[name]))
        self.say("looper ->", name, "" if ok else "(no ack)")
        return ok

    async def refresh(self):
        for m, fn in ((proto.m_get_looper_cfg(), self._cfg_from), (proto.m_get_looper(), self._status_from)):
            try:
                fn((await self.amp.request(m)).get("raw"))
            except asyncio.TimeoutError:
                pass
        if self.layers and self.phase == "empty":
            self.set_phase("stopped")
        self.changed()

    async def refresh_status(self, delay=0.0):
        await asyncio.sleep(delay)
        try:
            self._status_from((await self.amp.request(proto.m_get_looper())).get("raw"))
        except Exception:
            return
        self.changed()

    # ---------- layer level ----------
    async def _arm_level(self):
        if self.level is None:
            return
        try:
            cur = await self.hooks.amp_volume()
            if self.restore is None:
                self.restore = cur
            await self.hooks.set_amp_volume(self.level / 10)
        except Exception as e:
            self.say("looper level", e)

    def _restore_later(self):
        if self.restore is not None:
            v, self.restore = self.restore, None
            asyncio.get_event_loop().create_task(self.hooks.set_amp_volume(v))

    # ---------- transport ----------
    async def command(self, cmd):
        cmd = {"recdub": "record", "rec": "record", "main": "record", "toggle": "playstop", "stopdub": "enddub",
               "stoprec": "finish", "end": "finish"}.get(cmd, cmd)
        f = getattr(self, "do_" + cmd, None)
        if not f:
            raise LooperError(f"unknown looper command {cmd!r}")
        await f()
        await self.refresh_status(0.2)
        return self.phase

    async def do_record(self):
        """The one-button looper: record, finish, overdub, end overdub."""
        p = self.phase
        if p == "empty":
            await self._start_take()
        elif p == "countin":
            await self.do_cancel()
        elif p == "recording":
            await self.do_finish()
        elif p in ("playing", "stopped"):
            await self.do_dub()
        elif p == "dubbing":
            await self.do_enddub()

    async def _start_take(self):
        if self.task and not self.task.done():
            return
        await self._arm_level()
        if self.cfg["click"]:
            t0, w0 = time.monotonic(), time.time() + SEND_LAG
            await self._send("countin")
            self.set_phase("countin", w0)
            self.changed()
            self.task = asyncio.get_event_loop().create_task(self._after_countin(t0 + self.bar_s()))
        else:
            w0 = time.time() + SEND_LAG
            await self._send("rec")
            self.set_phase("recording", w0)

    async def _after_countin(self, at):
        await asyncio.sleep(max(0, at - time.monotonic()))
        if self.phase != "countin":
            return
        w0 = time.time() + SEND_LAG
        await self._send("rec")
        self.set_phase("recording", w0)
        self.changed()

    async def do_cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
        if self.phase in ("countin", "recording") and not self.layers:
            await self._send("stop")
            await self._send("delete")
            self.set_phase("empty")
        self._restore_later()

    async def do_finish(self):
        if self.phase == "dubbing":
            return await self.do_enddub()
        if self.phase != "recording":
            return
        await self._send("stoprec")
        await self._send("done")
        await self._send("play")
        self.layers = max(self.layers, 1)
        self.set_phase("playing")
        self._restore_later()

    async def do_dub(self):
        if not self.layers and self.phase not in ("playing",):
            raise LooperError("nothing to dub over yet: record a loop first")
        await self._arm_level()
        await self._send("dub")
        await self._send("play")
        self.set_phase("dubbing")

    async def do_enddub(self):
        await self._send("stopdub")
        self.set_phase("playing")
        self._restore_later()

    async def do_play(self):
        if self.layers:
            await self._send("play")
            self.set_phase("playing")

    async def do_stop(self):
        if self.phase == "countin":
            return await self.do_cancel()
        if self.phase == "recording":
            await self.do_finish()
        elif self.phase == "dubbing":
            await self.do_enddub()
        await self._send("stop")
        self.set_phase("stopped" if self.layers else "empty")
        self._restore_later()

    async def do_playstop(self):
        if self.phase in ("playing", "dubbing", "recording", "countin"):
            await self.do_stop()
        else:
            await self.do_play()

    async def do_undo(self):
        await self._send("undo")

    async def do_redo(self):
        await self._send("redo")

    async def do_delete(self):
        if self.task and not self.task.done():
            self.task.cancel()
        if self.phase in ("playing", "dubbing", "recording", "countin"):
            await self._send("stop")
        await self._send("delete")
        self.layers, self.can_redo = 0, False
        self.set_phase("empty")
        self._restore_later()

    # ---------- settings ----------
    def _merge(self, b):
        c = dict(self.cfg)
        if "bpm" in b:
            c["bpm"] = int(round(float(b["bpm"])))
            if not 40 <= c["bpm"] <= 250:
                raise LooperError("BPM goes from 40 to 250")
        if "bars" in b:
            v = b["bars"]
            if str(v).lower() == "free":
                c["free"] = True
            else:
                v = int(v)
                if v not in BARS:
                    raise LooperError(f"bars is one of {BARS} or free")
                c["bars"], c["free"] = v, False
        if "free" in b:
            c["free"] = bool(b["free"])
        if "feel" in b:
            if b["feel"] not in ("straight", "shuffle"):
                raise LooperError("feel is straight or shuffle")
            c["feel"] = b["feel"]
        if "click" in b:
            c["click"] = bool(b["click"])
        if "click_rec" in b:
            c["x"] = bool(b["click_rec"])
        if c["free"]:
            c["bars"] = max(1, min(c["bpm"] // 4, 63))
        L = self.length_s(c)
        if L and L * 1000 > c["max_ms"]:
            raise LooperError(f"{c['bars']} bars at {c['bpm']} BPM is {L:.1f} s; the amp stops at {c['max_ms'] // 1000} s")
        return c

    def _payload(self, c):
        pl = proto.Payload().int(c["bpm"]).byte(3 if c["feel"] == "shuffle" else 4).byte(c["bars"])
        pl.onoff(c["free"]).onoff(c["click"]).onoff(c["x"]).int(c["max_ms"])
        return bytes(pl.b)

    def _differs(self):
        w = self.want or {}
        cur = dict(self.cfg, click_rec=self.cfg["x"])
        return any(w.get(k) is not None and w[k] != cur[k] for k in ("bpm", "bars", "free", "feel", "click", "click_rec"))

    async def _reapply(self):
        await asyncio.sleep(0.3)
        if self.want and self._differs():
            self.say("looper: preset changed the tempo, putting", self.want.get("bpm"), "back")
            await self.set_config(dict(self.want), remember=False)

    async def set_config(self, b, remember=True):
        timing = any(k in b for k in ("bpm", "bars", "free", "feel"))
        if timing and self.layers and self.phase != "empty":
            raise LooperError("tempo and length are fixed once a loop exists: delete it first")
        if "hold" in b:
            self.hold = bool(b["hold"])
            self._save(hold=self.hold)
        c = self._merge(b)
        if remember:
            self.want = {k: c[k] for k in ("bpm", "bars", "free", "feel", "click")}
            self.want["click_rec"] = c["x"]
            self._save(want=self.want)
        ok = await self.amp.send((0x01, 0x76, self._payload(c)))
        try:
            self._cfg_from((await self.amp.request(proto.m_get_looper_cfg())).get("raw"))
        except asyncio.TimeoutError:
            pass
        self.changed()
        return ok

    async def set_level(self, v):
        self.level = None if v is None or v == "" else max(0.0, min(10.0, round(float(v), 1)))
        self._save(level=self.level)
        if self.phase in ("recording", "dubbing", "countin") and self.level is not None:
            await self.hooks.set_amp_volume(self.level / 10)
        self.changed()

    # ---------- saved setups ----------
    def save_setup(self, name, preset=None):
        name = name.strip()[:40]
        if not name:
            raise LooperError("a setup needs a name")
        s = [x for x in self.setups() if x["name"].lower() != name.lower()]
        s.append({"name": name, "bpm": self.cfg["bpm"], "bars": "free" if self.cfg["free"] else self.cfg["bars"],
                  "feel": self.cfg["feel"], "click": self.cfg["click"], "level": self.level, "preset": preset,
                  "saved": time.strftime("%Y-%m-%d %H:%M")})
        self._save(setups=s)
        self.changed()
        return s[-1]

    def find_setup(self, name):
        k = name.strip().lower()
        hits = [x for x in self.setups() if x["name"].lower() == k] or [x for x in self.setups() if k in x["name"].lower()]
        if len(hits) != 1:
            raise LooperError(f"no single setup called {name!r}")
        return hits[0]

    def delete_setup(self, name):
        x = self.find_setup(name)
        self._save(setups=[s for s in self.setups() if s is not x and s["name"] != x["name"]])
        self.changed()
