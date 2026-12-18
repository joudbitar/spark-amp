"""Spark amp wire protocol: build messages for the amp and parse what it sends back.

The payload inside each message is MessagePack-style: 0xa0+n short string, 0xd9 long string,
0xca float32, 0xc2/0xc3 false/true, 0x90+n array, 0xcc uint8, 0xcd uint16.
On the wire every 7 bytes get a leading byte that holds their high bits ("7-bit encoding"),
so 0xf0 and 0xf7 only ever appear as chunk start and end markers.
"""
import struct

TO_AMP = b"\x53\xfe"
FROM_AMP = b"\x41\xff"
MAX_CHUNK = 0x80      # 8-bit payload bytes per chunk, before 7-bit encoding
MAX_BLOCK = 0xAD      # bytes per 01fe block sent to the amp
BLE_PACKET = 0x64     # Spark 2 / MINI want BLE writes of at most 100 bytes


# ---------- building ----------

class Payload:
    def __init__(self):
        self.b = bytearray()

    def byte(self, v):
        self.b.append(v & 0xFF); return self

    def raw(self, bs):
        self.b += bytes(bs); return self

    def string(self, s):
        e = s.encode()
        if len(e) > 31:
            self.b += b"\xd9" + bytes([len(e)]) + e
        else:
            self.b += bytes([0xA0 + len(e)]) + e
        return self

    def prefixed(self, s):
        e = s.encode()
        self.b.append(len(e))
        return self.string(s)

    def float(self, f):
        self.b += b"\xca" + struct.pack(">f", f); return self

    def onoff(self, on):
        self.b.append(0xC3 if on else 0xC2); return self

    def int(self, n):
        if n < 0x80:
            self.b.append(n)
        elif n < 0x100:
            self.b += bytes([0xCC, n])
        else:
            self.b += b"\xcd" + struct.pack(">H", n)
        return self


def _to7(chunk: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(chunk), 7):
        seq = chunk[i:i + 7]
        hi = 0
        for j, b in enumerate(seq):
            if b & 0x80:
                hi |= 1 << j
        out.append(hi)
        out += bytes(b & 0x7F for b in seq)
    return bytes(out)


def build_blocks(cmd: int, sub: int, data: bytes, seq: int) -> list[list[bytes]]:
    """Like build(), but grouped per 01fe block: a list of blocks, each a list of BLE packets.
    Multi-block messages (full presets) must go one block at a time: the amp answers each
    block but the last with an intermediate ack (05 xx) and drops the message if blocks
    arrive before that (same flow as Ignitron's sendNextRequest)."""
    wire = b"".join(build(cmd, sub, data, seq))
    blocks, i = [], 0
    while i < len(wire):
        n = wire[i + 6]
        blk = wire[i:i + n]
        blocks.append([blk[j:j + BLE_PACKET] for j in range(0, len(blk), BLE_PACKET)])
        i += n
    return blocks


def build(cmd: int, sub: int, data: bytes, seq: int) -> list[bytes]:
    """Return the BLE packets (each <= BLE_PACKET bytes) that carry one message."""
    data = bytes(data)
    n = max(1, (len(data) + MAX_CHUNK - 1) // MAX_CHUNK)
    chunks = []
    for i in range(n):
        part = data[i * MAX_CHUNK:(i + 1) * MAX_CHUNK]
        if n > 1:
            part = bytes([n, i, len(part)]) + part
        d7 = _to7(part)
        x = 0
        for b in d7:
            x ^= b
        chunks.append(bytes([0xF0, 0x01, seq & 0x7F, x, cmd, sub]) + d7 + b"\xf7")
    stream = b"".join(chunks)
    blocks = []
    while stream:
        room = MAX_BLOCK - 16
        body, stream = stream[:room], stream[room:]
        blocks.append(b"\x01\xfe\x00\x00" + TO_AMP + bytes([16 + len(body)]) + bytes(9) + body)
    wire = b"".join(blocks)
    return [wire[i:i + BLE_PACKET] for i in range(0, len(wire), BLE_PACKET)]


# ---------- parsing ----------

def _to8(d7: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(d7), 8):
        hi = d7[i]
        for j, b in enumerate(d7[i + 1:i + 8]):
            out.append(b | 0x80 if hi & (1 << j) else b)
    return bytes(out)


class Assembler:
    """Feed raw notification bytes; get back complete messages as (cmd, sub, data8, seq)."""

    def __init__(self):
        self.buf = bytearray()
        self.multi = {}

    def feed(self, data: bytes):
        self.buf += data
        out = []
        while True:
            # drop 01fe block headers wherever they appear (16 bytes)
            h = self.buf.find(b"\x01\xfe\x00\x00")
            if h != -1 and len(self.buf) >= h + 16 and self.buf[h + 4:h + 6] in (FROM_AMP, TO_AMP):
                del self.buf[h:h + 16]
                continue
            s = self.buf.find(b"\xf0\x01")
            if s == -1:
                if len(self.buf) > 4096:
                    self.buf.clear()
                break
            e = self.buf.find(b"\xf7", s)
            if e == -1:
                if s:
                    del self.buf[:s]
                break
            chunk = bytes(self.buf[s:e])
            del self.buf[:e + 1]
            if len(chunk) < 6:
                continue
            seq, cmd, sub = chunk[2], chunk[4], chunk[5]
            d8 = _to8(chunk[6:])
            if sub == 0x01 and cmd in (0x01, 0x03) and len(d8) >= 3 and d8[0] >= 1 and d8[1] < d8[0]:
                key = (cmd, sub)
                total, idx = d8[0], d8[1]
                parts = self.multi.setdefault(key, {})
                parts[idx] = d8[3:]
                if len(parts) == total:
                    whole = b"".join(parts[i] for i in range(total))
                    del self.multi[key]
                    out.append((cmd, sub, whole, seq))
                continue
            out.append((cmd, sub, d8, seq))
        return out


class Reader:
    def __init__(self, data: bytes):
        self.d, self.i = data, 0

    def more(self):
        return self.i < len(self.d)

    def byte(self):
        b = self.d[self.i]; self.i += 1; return b

    def take(self, n):
        v = self.d[self.i:self.i + n]; self.i += n; return v

    def string(self):
        b = self.byte()
        if b == 0xD9:
            n = self.byte()
        elif 0xA0 <= b <= 0xBF:
            n = b - 0xA0
        else:  # length prefix byte, then the real string tag
            return self.string()
        return self.take(n).decode("utf-8", "replace")

    def float(self):
        tag = self.byte()
        if tag != 0xCA:
            raise ValueError(f"expected float tag ca, got {tag:02x} at {self.i - 1}")
        return struct.unpack(">f", self.take(4))[0]

    def onoff(self):
        return self.byte() == 0xC3

    def int(self):
        b = self.byte()
        if b in (0xCC, 0xD0):
            return self.byte()
        if b == 0xCD:
            return struct.unpack(">H", self.take(2))[0]
        if b == 0xCE:
            return struct.unpack(">I", self.take(4))[0]
        return b

    def value(self):
        """Generic MessagePack-ish value, for messages we don't have a parser for."""
        b = self.d[self.i]
        if b < 0x80:
            self.i += 1; return b
        if 0xA0 <= b <= 0xBF or b == 0xD9:
            return self.string()
        if b == 0xCA:
            return self.float()
        if b in (0xC2, 0xC3):
            self.i += 1; return b == 0xC3
        if b in (0xCC, 0xCD, 0xCE, 0xD0):
            return self.int()
        if 0x90 <= b <= 0x9F:
            self.i += 1; return [self.value() for _ in range(b - 0x90)]
        self.i += 1
        return f"0x{b:02x}"


def generic(data: bytes):
    r, out = Reader(data), []
    try:
        while r.more():
            out.append(r.value())
    except Exception:
        out.append({"undecoded": data[r.i:].hex(" ")})
    return out


def parse_preset(data: bytes) -> dict:
    r = Reader(data)
    kind = r.byte()
    num = r.byte()
    p = {"slot": None if kind == 1 else num, "uuid": r.string(), "name": r.string(),
         "version": r.string(), "description": r.string(), "icon": r.string(), "bpm": round(r.float(), 3)}
    n = r.byte() - 0x90
    pedals = []
    for _ in range(n):
        name = r.string()
        on = r.onoff()
        k = r.byte() - 0x90
        params = []
        for _ in range(k):
            idx = r.byte()
            r.byte()  # 0x91: each value is a one-element array
            params.append((idx, r.float()))
        pedals.append({"name": name, "on": on, "params": [round(v, 4) for _, v in sorted(params)]})
    p["pedals"] = pedals
    p["checksum"] = r.byte() if r.more() else None
    return p


def preset_payload(p: dict, target=0x7F) -> bytes:
    """Payload for 01 01 (load a full preset). target 0x7f = the amp's live/temporary slot."""
    pl = Payload().byte(0).byte(target)
    pl.b += b"\xd9" + bytes([len(p["uuid"])]) + p["uuid"].encode()
    pl.string(p.get("name", "Claude")).string(p.get("version", "0.7"))
    pl.string(p.get("description", "")).string(p.get("icon", "icon.png")).float(p.get("bpm", 120.0))
    pl.byte(0x90 + len(p["pedals"]))
    for ped in p["pedals"]:
        pl.string(ped["name"]).onoff(ped["on"]).byte(0x90 + len(ped["params"]))
        for i, v in enumerate(ped["params"]):
            pl.byte(i).byte(0x91).float(float(v))
    body = bytes(pl.b[2:])
    pl.byte(sum(body) % 256)
    return bytes(pl.b)


# ---------- message catalogue (to amp) ----------

def m_get_preset(hw=None):          # hw None = current live preset, else 0-based slot
    return 0x02, 0x01, bytes([0x01, 0x00]) if hw is None else bytes([0x00, hw])

def m_get_hw_preset():  return 0x02, 0x10, b""
def m_get_name():       return 0x02, 0x11, b""
def m_get_serial():     return 0x02, 0x23, b""
def m_get_checksums8(): return 0x02, 0x2B, b"\x00"
def m_get_firmware():   return 0x02, 0x2F, b""
def m_get_status():     return 0x02, 0x71, b""
def m_get_looper_cfg(): return 0x02, 0x76, b""
def m_get_looper():     return 0x02, 0x78, b""

def m_set_hw_preset(n):  # 0-based
    return 0x01, 0x38, bytes([0x00, n])

def m_param(effect, idx, val):
    return 0x01, 0x04, bytes(Payload().prefixed(effect).byte(idx).float(val).b)

def m_toggle(effect, on):
    return 0x01, 0x15, bytes(Payload().prefixed(effect).onoff(on).byte(0).b)

def m_swap(old, new):
    return 0x01, 0x06, bytes(Payload().prefixed(old).prefixed(new).b)

def m_load_preset(p):
    return 0x01, 0x01, preset_payload(p)

def m_tuner(on):
    return 0x01, 0x65, bytes([0xC3 if on else 0xC2])

def m_looper(cmd):
    return 0x01, 0x75, bytes([cmd])

def m_store_hw(n):  # save the live preset into hardware slot n (0-based)
    return 0x01, 0x27, bytes([0x00, n])

LOOPER = {"countin": 0x02, "rec": 0x04, "stoprec": 0x05, "retry": 0x06, "done": 0x07, "play": 0x08,
          "stop": 0x09, "delete": 0x0A, "dub": 0x0B, "stopdub": 0x0C, "undo": 0x0D, "redo": 0x0E}

NOTES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def describe(cmd, sub, data):
    """Turn a message from the amp into a dict."""
    try:
        r = Reader(data)
        if cmd == 0x03 and sub == 0x01:
            return {"type": "preset", **parse_preset(data)}
        if cmd == 0x03 and sub in (0x10, 0x38):
            r.byte(); return {"type": "hw_preset", "slot": r.byte()}
        if cmd == 0x03 and sub == 0x27:
            r.byte(); return {"type": "stored", "slot": r.byte()}
        if cmd == 0x03 and sub == 0x11:
            return {"type": "name", "name": r.string()}
        if cmd == 0x03 and sub == 0x23:
            return {"type": "serial", "serial": r.string().rstrip("\xf7")}
        if cmd == 0x03 and sub == 0x37:
            e = r.string(); i = r.byte(); return {"type": "param", "effect": e, "index": i, "value": round(r.float(), 4)}
        if cmd == 0x03 and sub == 0x15:
            e = r.string(); return {"type": "toggle", "effect": e, "on": r.onoff()}
        if cmd == 0x03 and sub == 0x06:
            return {"type": "swap", "old": r.string(), "new": r.string()}
        if cmd == 0x03 and sub == 0x64:
            # amp sends 0..1 with 0.5 = in tune (cents = raw*100 - 50); note 0x0e or negative raw = no signal.
            # offset below is normalised to -1..+1 (±50 cents), 0 = in tune.
            n = r.byte(); raw = r.float()
            if n == 0x0E or raw < 0:
                return {"type": "tuner", "note": None, "offset": 0.0, "cents": None}
            return {"type": "tuner", "note": NOTES[n % 12], "offset": round((raw - 0.5) * 2, 3),
                    "cents": round(raw * 100 - 50)}
        if cmd == 0x03 and sub == 0x65:
            return {"type": "tuner_on", "on": r.onoff()}
        if cmd == 0x03 and sub == 0x63:
            return {"type": "tap_tempo", "bpm": round(r.float(), 2)}
        if cmd == 0x03 and sub == 0x6B:
            return {"type": "input_volume", "value": round(r.float(), 4)}
        if cmd == 0x03 and sub == 0x2F:
            if data[:1] == b"\xce":
                return {"type": "firmware", "version": ".".join(str(b) for b in data[1:5])}
            return {"type": "firmware", "raw": generic(data)}
        if cmd == 0x03 and sub == 0x71:
            return {"type": "status", "raw": generic(data)}
        if cmd == 0x03 and sub == 0x76:
            return {"type": "looper_config", "raw": generic(data)}
        if cmd == 0x03 and sub == 0x78:
            return {"type": "looper_status", "raw": generic(data)}
        if cmd == 0x03 and sub == 0x75:
            return {"type": "looper_event", "code": data[0] if data else None}
        if cmd == 0x03 and sub == 0x77:
            return {"type": "measure", "value": round(r.float(), 3)}
        if cmd in (0x04, 0x05):
            return {"type": "ack", "of": f"{sub:02x}"}
    except Exception as e:  # keep going on surprises; return raw
        return {"type": f"{cmd:02x}{sub:02x}", "error": str(e), "hex": data.hex(" ")}
    return {"type": f"{cmd:02x}{sub:02x}", "raw": generic(data), "hex": data.hex(" ")}
