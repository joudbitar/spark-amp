"""Bluetooth LE link to the Spark 2. Needs a process with Bluetooth permission
(Terminal.app or SparkBridge.app), not a Claude session."""
import asyncio
import time

from bleak import BleakClient, BleakScanner

import proto

NAME = "Spark 2 BLE"
SERVICE = "0000ffc0-0000-1000-8000-00805f9b34fb"
WRITE = "0000ffc1-0000-1000-8000-00805f9b34fb"
NOTIFY = "0000ffc2-0000-1000-8000-00805f9b34fb"
PACKET_GAP = 0.02   # seconds between BLE packets of one message


class Spark:
    def __init__(self, on_event=None, log=None):
        self.client = None
        self.seq = 0
        self.asm = proto.Assembler()
        self.waiters = []          # (predicate, future)
        self.on_event = on_event   # called with every decoded message from the amp
        self.log = log or (lambda *a: None)
        self.lock = asyncio.Lock()
        self.address = None

    @property
    def connected(self):
        return bool(self.client and self.client.is_connected)

    async def connect(self, timeout=12):
        dev = await BleakScanner.find_device_by_name(NAME, timeout=timeout)
        if not dev:
            raise RuntimeError(f"'{NAME}' not found. Is the amp on and not held by the phone app?")
        self.address = dev.address
        self.client = BleakClient(dev, disconnected_callback=lambda _: self.log("disconnected"))
        await self.client.connect()
        await self.client.start_notify(NOTIFY, self._rx)
        self.log("connected", dev.address)

    async def close(self):
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    def _rx(self, _, data: bytearray):
        for cmd, sub, d8, seq in self.asm.feed(bytes(data)):
            msg = proto.describe(cmd, sub, d8)
            msg["_cmd"], msg["_sub"] = cmd, sub
            self.log("rx", f"{cmd:02x}{sub:02x}", msg.get("type"))
            for pred, fut in list(self.waiters):
                if not fut.done() and pred(cmd, sub, msg):
                    fut.set_result(msg)
            if self.on_event:
                try:
                    self.on_event(msg)
                except Exception as e:
                    self.log("event handler error", e)

    async def _write(self, cmd, sub, data):
        self.seq = (self.seq % 0x7F) + 1
        for pkt in proto.build(cmd, sub, data, self.seq):
            await self.client.write_gatt_char(WRITE, pkt, response=False)
            await asyncio.sleep(PACKET_GAP)

    async def request(self, msg, timeout=4.0):
        """Send a 02 xx request and wait for the matching 03 xx answer."""
        cmd, sub, data = msg
        fut = asyncio.get_running_loop().create_future()
        pred = (lambda c, s, m: c == 0x03 and s == sub)
        self.waiters.append((pred, fut))
        try:
            async with self.lock:
                await self._write(cmd, sub, data)
                return await asyncio.wait_for(fut, timeout)
        finally:
            self.waiters.remove((pred, fut))

    async def send(self, msg, timeout=2.0):
        """Send a 01 xx command; wait briefly for the amp's 04 ack. Returns True if acked."""
        cmd, sub, data = msg
        fut = asyncio.get_running_loop().create_future()
        pred = (lambda c, s, m: c in (0x04, 0x05) and s == sub)
        self.waiters.append((pred, fut))
        try:
            async with self.lock:
                await self._write(cmd, sub, data)
                try:
                    await asyncio.wait_for(fut, timeout)
                    return True
                except asyncio.TimeoutError:
                    return False
        finally:
            self.waiters.remove((pred, fut))

    async def send_blocks(self, msg, timeout=3.0):
        """Send a multi-block 01 xx message (a full preset) one 01fe block at a time, waiting
        for the amp's intermediate ack (05 xx) between blocks and the final ack (04 xx) at the end.
        Returns what came back per block."""
        cmd, sub, data = msg
        self.seq = (self.seq % 0x7F) + 1
        blocks = proto.build_blocks(cmd, sub, data, self.seq)
        out = []
        async with self.lock:
            for blk in blocks:
                fut = asyncio.get_running_loop().create_future()
                pred = (lambda c, s, m: c in (0x04, 0x05) and s == sub)
                self.waiters.append((pred, fut))
                try:
                    for pkt in blk:
                        await self.client.write_gatt_char(WRITE, pkt, response=False)
                        await asyncio.sleep(PACKET_GAP)
                    try:
                        m = await asyncio.wait_for(fut, timeout)
                        out.append(f"{m['_cmd']:02x}{sub:02x}")
                    except asyncio.TimeoutError:
                        out.append("timeout")
                        break
                finally:
                    self.waiters.remove((pred, fut))
        return out

    async def primed(self, msg, ack=False):
        """Send a 01 04 / 01 06 command so the Spark 2 actually applies it.

        Firmware 2.6.2 quirk, found by testing (see NOTES.md): these commands are dropped unless
        the message right before them is an 01 15 on/off whose payload is exactly one byte longer.
        A toggle of a made-up effect name of that length is acked and changes nothing.
        """
        cmd, sub, data = msg
        n = len(data) - 3
        if not 1 <= n <= 255:
            raise ValueError(f"cannot prime a {len(data)}-byte payload")
        async with self.lock:
            fut = asyncio.get_running_loop().create_future()
            pred = (lambda c, s, m: c in (0x04, 0x05) and s == 0x15)
            self.waiters.append((pred, fut))
            try:
                await self._write(*proto.m_toggle("X" * n, False))
                try:
                    await asyncio.wait_for(fut, 0.6)
                except asyncio.TimeoutError:
                    pass
            finally:
                self.waiters.remove((pred, fut))
            if not ack:
                await self._write(cmd, sub, data)
                return True
            fut = asyncio.get_running_loop().create_future()
            pred = (lambda c, s, m: c in (0x04, 0x05) and s == sub)
            self.waiters.append((pred, fut))
            try:
                await self._write(cmd, sub, data)
                try:
                    await asyncio.wait_for(fut, 2.0)
                    return True
                except asyncio.TimeoutError:
                    return False
            finally:
                self.waiters.remove((pred, fut))

    # ---- convenience ----
    async def info(self):
        out = {"time": time.strftime("%Y-%m-%d %H:%M:%S")}
        for key, m in [("name", proto.m_get_name()), ("serial", proto.m_get_serial()),
                       ("firmware", proto.m_get_firmware()), ("hw_preset", proto.m_get_hw_preset()),
                       ("status", proto.m_get_status())]:
            try:
                out[key] = await self.request(m)
            except asyncio.TimeoutError:
                out[key] = None
        return out

    async def preset(self, hw=None, timeout=6.0):
        return await self.request(proto.m_get_preset(hw), timeout=timeout)
