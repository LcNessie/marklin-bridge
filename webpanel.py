#!/usr/bin/env python3
"""Pure-stdlib Web Dashboard for the Märklin 60117 TCP CAN Bridge.

Connects to bridge.py (TCP :15731 + optional HTTP /status :15732) and serves
an interactive SVG layout map & locomotive controller over HTTP + SSE.

Zero external Python packages required — Python standard library only.

Usage:
    python webpanel.py --host 192.168.1.160
    python webpanel.py --host 192.168.1.160 --web-host 0.0.0.0 --web-port 8080
    python webpanel.py --host 192.168.1.160 --read-only
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import logging
import signal
import socket
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from can_frame import (
    CMD_NAMES,
    DEVICE_TYPES,
    FRAME_LEN,
    SYSTEM_SUBCMD_NAMES,
    CanFrame,
    make_frame,
    make_ping,
)

# Distinct CAN hash so webpanel.py and mbviewer.py (0x4712) can coexist cleanly
WEBPANEL_HASH = 0x4713
DCC_TURNOUT_BASE = 0x3800
MM2_TURNOUT_BASE = 0x3000

# WinterWonderland DCC turnout map (addresses 1..5 -> 0x3800..0x3804)
DEFAULT_TURNOUTS: list[dict[str, Any]] = [
    {"address": 1, "label": "W1", "name": "Lower Left (Yard Entry)"},
    {"address": 2, "label": "W2", "name": "Lower Left Inner (Yard Split)"},
    {"address": 3, "label": "W3", "name": "Upper Left (Top Outside Siding)"},
    {"address": 4, "label": "W4", "name": "Lower Right (Bottom Outside Siding)"},
    {"address": 5, "label": "W5", "name": "Upper Right (Top Inner Siding)"},
]

log = logging.getLogger("webpanel")


# --- CAN command builders ---
def make_system_cmd(subcmd: int, uid: int = 0, hash_val: int = WEBPANEL_HASH) -> bytes:
    return make_frame(0x00, uid.to_bytes(4, "big") + bytes([subcmd]), hash_val=hash_val, dlc=5)


def make_status_query(uid: int, channel: int, hash_val: int = WEBPANEL_HASH) -> bytes:
    payload = uid.to_bytes(4, "big") + bytes([0x0B, channel & 0xFF])
    return make_frame(0x00, payload, hash_val=hash_val, dlc=6)


def make_accessory_cmd(
    uid: int, position: int, power: int, hash_val: int = WEBPANEL_HASH
) -> bytes:
    payload = uid.to_bytes(4, "big") + bytes([position & 0xFF, power & 0xFF])
    return make_frame(0x0B, payload, hash_val=hash_val, dlc=6)


def make_loco_speed_cmd(uid: int, speed: int, hash_val: int = WEBPANEL_HASH) -> bytes:
    clamped = max(0, min(1000, int(speed)))
    payload = uid.to_bytes(4, "big") + clamped.to_bytes(2, "big")
    return make_frame(0x04, payload, hash_val=hash_val, dlc=6)


def make_loco_dir_cmd(uid: int, direction: int, hash_val: int = WEBPANEL_HASH) -> bytes:
    # 1 = FWD, 2 = REV, 3 = toggle
    if direction not in (1, 2, 3):
        raise ValueError(f"Invalid direction: {direction}")
    payload = uid.to_bytes(4, "big") + bytes([direction])
    return make_frame(0x05, payload, hash_val=hash_val, dlc=5)


def make_loco_func_cmd(
    uid: int, fn: int, on: bool, hash_val: int = WEBPANEL_HASH
) -> bytes:
    if not (0 <= fn <= 31):
        raise ValueError(f"Invalid function index: {fn}")
    payload = uid.to_bytes(4, "big") + bytes([fn, 1 if on else 0])
    return make_frame(0x06, payload, hash_val=hash_val, dlc=6)


def decode_track_proto(mask: int) -> str:
    parts: list[str] = []
    if mask & 0x01:
        parts.append("MM2")
    if mask & 0x02:
        parts.append("mfx")
    if mask & 0x04:
        parts.append("DCC")
    return "+".join(parts) if parts else f"0x{mask:02X}"


# --- Live state model ---
@dataclass
class DeviceInfo:
    uid: int
    hash_val: int
    ver_hi: int
    ver_lo: int
    dev_type: int
    name: str
    last_seen: float = 0.0
    pings: int = 0


@dataclass
class LocoInfo:
    uid: int
    name: str
    speed: int = 0  # 0..1000
    direction: int = 1  # 1=FWD, 2=REV
    funcs: set[int] = field(default_factory=set)
    last_seen: float = 0.0
    roster_idx: int = 999


@dataclass
class TurnoutInfo:
    uid: int
    address: int
    label: str
    name: str
    proto: str = "DCC"
    position: int | None = None  # 0=Diverging/Red, 1=Straight/Green, None=Unknown
    energized: bool = False
    last_seen: float = 0.0


@dataclass
class ConfigStream:
    expected_len: int
    buf: bytearray = field(default_factory=bytearray)


class WebPanelState:
    """Thread/task-safe JSON-serializable CAN layout state."""

    def __init__(self, host: str, port: int, status_port: int, read_only: bool = False) -> None:
        self.host = host
        self.port = port
        self.status_port = status_port
        self.read_only = read_only

        self.started_at = time.monotonic()
        self.connected = False
        self.local_addr = ""
        self.conn_error = ""

        self.rx_count = 0
        self.tx_count = 0
        self.rx_times: collections.deque[float] = collections.deque()

        self.bridge_status: dict[str, Any] | None = None
        self.bridge_status_ts = 0.0

        self.track_power = "UNKNOWN"  # GO, STOP, HALT, OVERLOAD, UNKNOWN
        self.track_proto: int | None = None
        self.telemetry: dict[int, int] = {}

        self.devices: dict[int, DeviceInfo] = {}
        self.locos: dict[int, LocoInfo] = {}
        self.turnouts: dict[int, TurnoutInfo] = {
            DCC_TURNOUT_BASE + (t["address"] - 1): TurnoutInfo(
                uid=DCC_TURNOUT_BASE + (t["address"] - 1),
                address=t["address"],
                label=t["label"],
                name=t["name"],
                proto="DCC",
            )
            for t in DEFAULT_TURNOUTS
        }
        self._config_streams: dict[int, ConfigStream] = {}
        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=250)
        self.version = 0

    def bump(self) -> None:
        self.version += 1

    def add_event(
        self, kind: str, message: str, *, level: str = "info", chatter: bool = False
    ) -> None:
        self.events.append(
            {
                "ts": time.strftime("%H:%M:%S"),
                "kind": kind,
                "level": level,
                "message": message,
                "chatter": chatter,
            }
        )

    def rx_rate(self, now: float) -> float:
        cutoff = now - 5.0
        while self.rx_times and self.rx_times[0] < cutoff:
            self.rx_times.popleft()
        return round(len(self.rx_times) / 5.0, 1)

    def upstream_up(self, now: float) -> bool | None:
        if self.bridge_status and (now - self.bridge_status_ts) < 10.0:
            return bool(self.bridge_status.get("marklin", {}).get("upstream_connected", False))
        return None

    def gleisbox_uid(self) -> int | None:
        for dev in self.devices.values():
            if dev.dev_type == 0x0010:
                return dev.uid
        return None

    def _ensure_loco(self, uid: int) -> LocoInfo:
        loco = self.locos.get(uid)
        if loco is None:
            loco = LocoInfo(uid=uid, name=f"Loco 0x{uid:04X}")
            self.locos[uid] = loco
        return loco

    def _parse_config_text(self, text: str) -> None:
        if "[lokliste]" in text:
            idx = 0
            cur_name: str | None = None
            cur_uid: int | None = None

            def flush() -> None:
                nonlocal cur_name, cur_uid
                if cur_uid is not None and cur_name:
                    existing = self.locos.get(cur_uid)
                    if existing is None:
                        self.locos[cur_uid] = LocoInfo(
                            uid=cur_uid, name=cur_name, roster_idx=idx
                        )
                    else:
                        existing.name = cur_name
                        existing.roster_idx = idx
                cur_name = None
                cur_uid = None

            for raw_line in text.splitlines():
                line = raw_line.strip()
                if line.startswith(".idx="):
                    flush()
                    try:
                        idx = int(line.split("=", 1)[1])
                    except ValueError:
                        pass
                elif line.startswith(".name="):
                    cur_name = line.split("=", 1)[1].strip()
                elif line.startswith(".uid="):
                    try:
                        cur_uid = int(line.split("=", 1)[1].strip(), 0)
                    except ValueError:
                        pass
            flush()
            self.add_event("ROSTER", f"Loaded {len(self.locos)} locos from MS2 lokliste", level="ok")
        elif "[lokomotive]" in text:
            uid: int | None = None
            name: str | None = None
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if line.startswith(".uid=") and uid is None:
                    try:
                        uid = int(line.split("=", 1)[1].strip(), 0)
                    except ValueError:
                        pass
                elif line.startswith(".name=") and name is None:
                    name = line.split("=", 1)[1].strip()
            if uid is not None and name:
                self._ensure_loco(uid).name = name

    def handle_frame(self, f: CanFrame, now: float) -> None:
        self.rx_count += 1
        self.rx_times.append(now)
        self.bump()

        for dev in self.devices.values():
            if dev.hash_val == f.hash_val:
                dev.last_seen = now

        cmd = f.command
        data = f.data

        # PING (0x18)
        if cmd == 0x18:
            if f.response and f.dlc == 8:
                uid = int.from_bytes(data[0:4], "big")
                ver_hi, ver_lo = data[4], data[5]
                dev_type = int.from_bytes(data[6:8], "big")
                name = DEVICE_TYPES.get(dev_type, f"Device 0x{dev_type:04X}")
                dev = self.devices.get(uid)
                if dev is None:
                    dev = DeviceInfo(
                        uid=uid,
                        hash_val=f.hash_val,
                        ver_hi=ver_hi,
                        ver_lo=ver_lo,
                        dev_type=dev_type,
                        name=name,
                    )
                    self.devices[uid] = dev
                    self.add_event(
                        "FOUND", f"{name} (0x{uid:08X}, v{ver_hi}.{ver_lo})", level="ok"
                    )
                dev.hash_val = f.hash_val
                dev.ver_hi = ver_hi
                dev.ver_lo = ver_lo
                dev.last_seen = now
                dev.pings += 1
                self.add_event(
                    "PING", f"RESP {name} v{ver_hi}.{ver_lo}", level="dim", chatter=True
                )
            else:
                self.add_event("PING", f"REQ hash=0x{f.hash_val:04X}", level="dim", chatter=True)
            return

        # SYSTEM (0x00)
        if cmd == 0x00 and f.dlc >= 5:
            uid = int.from_bytes(data[0:4], "big")
            sub = data[4]
            sub_name = SYSTEM_SUBCMD_NAMES.get(sub, f"0x{sub:02X}")
            tag = "RESP" if f.response else "REQ"
            if sub == 0x00:
                prev = self.track_power
                self.track_power = "STOP"
                self.add_event(
                    "SYSTEM",
                    f"{tag} STOP (track power OFF)",
                    level="bad",
                    chatter=(not f.response) or (prev == "STOP"),
                )
            elif sub == 0x01:
                prev = self.track_power
                self.track_power = "GO"
                self.add_event(
                    "SYSTEM",
                    f"{tag} GO (track power ON)",
                    level="ok",
                    chatter=(not f.response) or (prev == "GO"),
                )
            elif sub == 0x02:
                self.track_power = "HALT"
                self.add_event("SYSTEM", f"{tag} HALT", level="warn", chatter=not f.response)
            elif sub == 0x03:
                loco = self._ensure_loco(uid)
                was_moving = loco.speed > 0
                loco.speed = 0
                loco.last_seen = now
                self.add_event(
                    "L-STOP",
                    f"{tag} {loco.name} (0x{uid:04X})",
                    level="warn",
                    chatter=(not f.response) or (not was_moving),
                )
            elif sub == 0x08 and f.dlc >= 6:
                changed = self.track_proto != data[5]
                self.track_proto = data[5]
                self.add_event(
                    "PROTO",
                    f"{tag} {decode_track_proto(data[5])}",
                    level="info",
                    chatter=(not f.response) or (not changed),
                )
            elif sub == 0x0A:
                self.track_power = "OVERLOAD"
                self.add_event("ALERT", "TRACK OVERLOAD!", level="bad")
            elif sub == 0x0B and f.response and f.dlc == 8:
                ch = data[5]
                val = int.from_bytes(data[6:8], "big")
                self.telemetry[ch] = val
                self.add_event("TELEM", f"Ch{ch} = {val} (0x{val:04X})", level="dim", chatter=True)
            else:
                self.add_event(
                    "SYSTEM", f"{tag} {sub_name} uid=0x{uid:08X}", level="info", chatter=not f.response
                )
            return

        # MFX discovery / bind / verify
        if cmd == 0x01:
            mfxuid = int.from_bytes(data[0:4], "big")
            bits = data[4] if f.dlc >= 5 else 0
            self.add_event("MFX-?", f"discovery 0x{mfxuid:08X} bits={bits}", level="dim", chatter=True)
            return
        if cmd == 0x02 and f.dlc >= 6:
            mfxuid = int.from_bytes(data[0:4], "big")
            sid = int.from_bytes(data[4:6], "big")
            loco_uid = 0x4000 | sid
            loco = self._ensure_loco(loco_uid)
            loco.last_seen = now
            self.add_event(
                "MFX",
                f"Bound {loco.name} (0x{mfxuid:08X} -> 0x{loco_uid:04X})",
                level="ok",
                chatter=not f.response,
            )
            return
        if cmd == 0x03 and f.dlc >= 6:
            self.add_event("MFX-V", f"verify sid={int.from_bytes(data[4:6], 'big')}", level="dim", chatter=True)
            return

        # LOCO SPEED (0x04)
        if cmd == 0x04 and f.dlc >= 6:
            uid = int.from_bytes(data[0:4], "big")
            spd = min(1000, int.from_bytes(data[4:6], "big"))
            loco = self._ensure_loco(uid)
            changed = loco.speed != spd
            loco.speed = spd
            loco.last_seen = now
            if f.response:
                self.add_event(
                    "SPEED",
                    f"{loco.name} -> {spd / 10.0:.1f}% ({spd}/1000)",
                    level="ok",
                    chatter=not changed,
                )
            return

        # LOCO DIR (0x05)
        if cmd == 0x05 and f.dlc >= 5:
            uid = int.from_bytes(data[0:4], "big")
            d = data[4]
            loco = self._ensure_loco(uid)
            changed = (d in (1, 2)) and (loco.direction != d)
            if d in (1, 2):
                loco.direction = d
            loco.last_seen = now
            if f.response and d in (1, 2):
                self.add_event(
                    "DIR",
                    f"{loco.name} -> {'FWD' if d == 1 else 'REV'}",
                    level="info",
                    chatter=not changed,
                )
            return

        # LOCO FUNC (0x06)
        if cmd == 0x06 and f.dlc >= 6:
            uid = int.from_bytes(data[0:4], "big")
            fn = data[4]
            val = bool(data[5])
            loco = self._ensure_loco(uid)
            changed = val != (fn in loco.funcs)
            if val:
                loco.funcs.add(fn)
            else:
                loco.funcs.discard(fn)
            loco.last_seen = now
            if f.response:
                self.add_event(
                    "FUNC",
                    f"{loco.name} F{fn} {'ON' if val else 'off'}",
                    level="warn" if val else "dim",
                    chatter=not changed,
                )
            return

        # ACCESSORY / TURNOUT (0x0B)
        if cmd == 0x0B and f.dlc >= 6:
            uid = int.from_bytes(data[0:4], "big")
            pos = data[4]
            pwr = bool(data[5])
            if uid >= DCC_TURNOUT_BASE:
                proto = "DCC"
                addr = (uid - DCC_TURNOUT_BASE) + 1
            elif uid >= MM2_TURNOUT_BASE:
                proto = "MM2"
                addr = (uid - MM2_TURNOUT_BASE) + 1
            else:
                proto = "ACC"
                addr = uid
            t = self.turnouts.get(uid)
            if t is None:
                t = TurnoutInfo(
                    uid=uid, address=addr, label=f"W{addr}", name=f"{proto} #{addr}", proto=proto
                )
                self.turnouts[uid] = t
            t.position = pos
            t.energized = pwr
            t.last_seen = now
            if f.response and pwr:
                aspect = "STRAIGHT" if pos == 1 else "DIVERGING"
                self.add_event("SWITCH", f"{t.label} ({t.name}) -> {aspect}", level="info")
            return

        # CONFIG DATA STREAM (0x21)
        if cmd == 0x21:
            if f.dlc in (6, 7):
                expected = int.from_bytes(data[0:4], "big")
                if 0 < expected <= 65536:
                    self._config_streams[f.hash_val] = ConfigStream(expected_len=expected)
            elif f.dlc == 8:
                stream = self._config_streams.get(f.hash_val)
                if stream is not None:
                    stream.buf.extend(data)
                    if len(stream.buf) >= stream.expected_len:
                        raw = bytes(stream.buf[: stream.expected_len])
                        del self._config_streams[f.hash_val]
                        self._parse_config_text(raw.decode("utf-8", errors="replace"))
            return

        if cmd == 0x20:
            name = data[: min(f.dlc, 8)].rstrip(b"\x00").decode("ascii", errors="replace")
            if not f.response:
                self.add_event("CONFIG", f"REQ '{name}'", level="dim", chatter=True)
            return

        cmd_name = CMD_NAMES.get(cmd, f"0x{cmd:02X}")
        self.add_event(
            cmd_name[:6],
            f"{'RESP' if f.response else 'REQ'} {data[: min(f.dlc, 8)].hex(' ')}",
            level="dim",
            chatter=True,
        )

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        up = self.upstream_up(now)

        # Approximate Gleisbox engineering units for convenience (raw always included)
        raw_curr = self.telemetry.get(1)
        raw_volt = self.telemetry.get(3)
        raw_temp = self.telemetry.get(4)

        locos_sorted = sorted(
            self.locos.values(), key=lambda l: (l.roster_idx, l.name.lower(), l.uid)
        )
        turnouts_sorted = sorted(self.turnouts.values(), key=lambda t: (t.proto, t.address))
        devices_sorted = sorted(self.devices.values(), key=lambda d: (d.dev_type, d.uid))

        return {
            "version": self.version,
            "read_only": self.read_only,
            "bridge": {
                "host": self.host,
                "port": self.port,
                "connected": self.connected,
                "local_addr": self.local_addr,
                "error": self.conn_error,
                "upstream_connected": up,
                "status": self.bridge_status if (now - self.bridge_status_ts) < 10.0 else None,
                "rx_count": self.rx_count,
                "tx_count": self.tx_count,
                "rx_rate": self.rx_rate(now),
                "uptime_s": int(now - self.started_at),
            },
            "track_power": self.track_power,
            "track_proto": decode_track_proto(self.track_proto) if self.track_proto is not None else None,
            "telemetry": {
                "current_raw": raw_curr,
                "voltage_raw": raw_volt,
                "temp_raw": raw_temp,
                "current_ma_est": round(raw_curr * 2.3) if raw_curr is not None else None,
                "voltage_v_est": round(raw_volt / 79.0, 1) if raw_volt is not None else None,
                "temp_c_est": round(raw_temp * 0.35, 1) if raw_temp is not None else None,
            },
            "devices": [
                {
                    "uid": f"0x{d.uid:08X}",
                    "hash": f"0x{d.hash_val:04X}",
                    "version": f"{d.ver_hi}.{d.ver_lo}",
                    "dev_type": f"0x{d.dev_type:04X}",
                    "name": d.name,
                    "age_s": round(max(0.0, now - d.last_seen), 1) if d.last_seen else None,
                    "pings": d.pings,
                }
                for d in devices_sorted
            ],
            "locos": [
                {
                    "uid": l.uid,
                    "uid_hex": f"0x{l.uid:04X}",
                    "name": l.name,
                    "speed": l.speed,
                    "speed_pct": round(l.speed / 10.0, 1),
                    "direction": l.direction,
                    "funcs": sorted(l.funcs),
                    "roster_idx": l.roster_idx,
                }
                for l in locos_sorted
            ],
            "turnouts": [
                {
                    "uid": t.uid,
                    "uid_hex": f"0x{t.uid:04X}",
                    "address": t.address,
                    "label": t.label,
                    "name": t.name,
                    "proto": t.proto,
                    "position": t.position,  # 1=STRAIGHT, 0=DIVERGE, None=UNKNOWN
                    "energized": t.energized,
                }
                for t in turnouts_sorted
            ],
            "events": list(self.events)[-80:],
        }


# --- Asyncio CAN bridge client + HTTP/SSE web server ---
class MarklinWebPanel:
    def __init__(
        self,
        bridge_host: str,
        bridge_port: int,
        status_port: int,
        web_host: str,
        web_port: int,
        read_only: bool = False,
        html_path: Path | None = None,
    ) -> None:
        self.state = WebPanelState(bridge_host, bridge_port, status_port, read_only=read_only)
        self.web_host = web_host
        self.web_port = web_port
        self.html_path = html_path or Path(__file__).with_name("webpanel.html")

        self.can_writer: asyncio.StreamWriter | None = None
        self.can_lock = asyncio.Lock()
        self.sse_queues: set[asyncio.Queue[str]] = set()
        self.stop_event = asyncio.Event()
        self._last_upstream_up: bool | None = None
        self._notify_pending = False

    def _schedule_broadcast(self) -> None:
        if self._notify_pending or not self.sse_queues:
            return
        self._notify_pending = True
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, self._flush_broadcast)

    def _flush_broadcast(self) -> None:
        self._notify_pending = False
        if not self.sse_queues:
            return
        payload = f"data: {json.dumps(self.state.snapshot())}\n\n"
        for q in list(self.sse_queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def send_can(self, frame: bytes) -> bool:
        async with self.can_lock:
            writer = self.can_writer
            if writer is None or writer.is_closing():
                return False
            try:
                writer.write(frame)
                await writer.drain()
                self.state.tx_count += 1
                self.state.bump()
                self._schedule_broadcast()
                return True
            except OSError as exc:
                log.warning("CAN send failed: %s", exc)
                return False

    async def refresh_bus(self, include_roster: bool = True) -> None:
        await self.send_can(make_ping(hash_val=WEBPANEL_HASH))
        # Query current track power / system status
        await self.send_can(make_frame(0x00, b"\x00\x00\x00\x00", hash_val=WEBPANEL_HASH, dlc=4))
        if include_roster:
            await asyncio.sleep(0.3)
            await self.send_can(make_frame(0x20, b"lokliste", hash_val=WEBPANEL_HASH, dlc=8))

    async def query_telemetry(self) -> bool:
        gb_uid = self.state.gleisbox_uid()
        if gb_uid is None:
            return False
        ok = True
        for ch in (1, 3, 4):
            ok = (await self.send_can(make_status_query(gb_uid, ch))) and ok
            await asyncio.sleep(0.03)
        return ok

    async def throw_turnout(self, address: int, position: int | str) -> tuple[bool, str]:
        uid = DCC_TURNOUT_BASE + (address - 1)
        t = self.state.turnouts.get(uid)
        if t is None:
            return False, f"Unknown turnout address {address}"
        if position == "toggle":
            next_pos = 0 if t.position == 1 else 1
        elif position in (0, 1):
            next_pos = int(position)
        else:
            return False, f"Invalid position {position!r}"

        if not await self.send_can(make_accessory_cmd(uid, next_pos, 1)):
            return False, "Bridge not connected"

        now = time.monotonic()
        t.position = next_pos
        t.energized = True
        t.last_seen = now
        aspect = "STRAIGHT" if next_pos == 1 else "DIVERGING"
        self.state.add_event("SWITCH", f"TX {t.label} ({t.name}) -> {aspect}", level="info")
        self.state.bump()
        self._schedule_broadcast()

        async def release_coil() -> None:
            await asyncio.sleep(0.20)
            await self.send_can(make_accessory_cmd(uid, next_pos, 0))
            t.energized = False
            self.state.bump()
            self._schedule_broadcast()

        asyncio.create_task(release_coil())
        return True, f"{t.label} -> {aspect}"

    async def can_loop(self) -> None:
        while not self.stop_event.is_set():
            writer: asyncio.StreamWriter | None = None
            try:
                log.info("Connecting to bridge at %s:%d ...", self.state.host, self.state.port)
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.state.host, self.state.port),
                    timeout=3.0,
                )
                sock = writer.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    except OSError:
                        pass

                self.can_writer = writer
                self.state.connected = True
                self.state.local_addr = str(writer.get_extra_info("sockname"))
                self.state.conn_error = ""
                self.state.add_event("LINK", f"Connected to {self.state.host}:{self.state.port}", level="ok")
                self.state.bump()
                self._schedule_broadcast()

                asyncio.create_task(self.refresh_bus(include_roster=True))

                while not self.stop_event.is_set():
                    raw = await reader.readexactly(FRAME_LEN)
                    frame = CanFrame.from_bytes(raw)
                    self.state.handle_frame(frame, time.monotonic())
                    self._schedule_broadcast()
            except asyncio.IncompleteReadError:
                self.state.conn_error = "Bridge closed connection"
            except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
                self.state.conn_error = str(exc)
            except asyncio.CancelledError:
                break
            finally:
                if self.can_writer is writer:
                    self.can_writer = None
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:
                        pass
                if self.state.connected:
                    self.state.add_event("LINK", f"Disconnected: {self.state.conn_error}", level="bad")
                self.state.connected = False
                self.state.track_power = "UNKNOWN"
                self.state.bump()
                self._schedule_broadcast()

            if not self.stop_event.is_set():
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

    async def status_poll_loop(self) -> None:
        if self.state.status_port <= 0:
            return
        url = f"http://{self.state.host}:{self.state.status_port}/status"

        def _fetch() -> dict[str, Any] | None:
            try:
                with urllib.request.urlopen(url, timeout=1.5) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception:
                return None

        while not self.stop_event.is_set():
            data = await asyncio.to_thread(_fetch)
            now = time.monotonic()
            if data is not None:
                self.state.bridge_status = data
                self.state.bridge_status_ts = now
                up_now = self.state.upstream_up(now)
                if up_now is not None and up_now != self._last_upstream_up:
                    prev = self._last_upstream_up
                    self._last_upstream_up = up_now
                    if not up_now:
                        self.state.track_power = "UNKNOWN"
                        if prev is True:
                            self.state.add_event("LINK", "60117 upstream is DOWN", level="warn")
                    elif prev is False and self.state.connected:
                        self.state.add_event("LINK", "60117 upstream is UP — refreshing bus", level="ok")
                        asyncio.create_task(self.refresh_bus(include_roster=not self.state.locos))
                self.state.bump()
                self._schedule_broadcast()
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    # --- Minimal stdlib HTTP/1.1 + SSE handler ---
    async def handle_http(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            req_line_raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not req_line_raw:
                return
            parts = req_line_raw.decode("latin-1").strip().split(" ")
            if len(parts) < 2:
                return
            method, raw_path = parts[0].upper(), parts[1]
            path = raw_path.split("?", 1)[0]

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                if b":" in line:
                    k, v = line.decode("latin-1").split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            body = b""
            content_len = int(headers.get("content-length", "0") or "0")
            if content_len > 0:
                if content_len > 65536:
                    await self._send_json(writer, 413, {"ok": False, "error": "Payload too large"})
                    return
                body = await asyncio.wait_for(reader.readexactly(content_len), timeout=5.0)

            if method == "GET" and path in ("/", "/index.html"):
                await self._send_html(writer)
                return

            if method == "GET" and path == "/api/state":
                await self._send_json(writer, 200, self.state.snapshot())
                return

            if method == "GET" and path == "/events":
                await self._handle_sse(writer)
                return

            if method == "POST" and path.startswith("/api/"):
                await self._handle_api_post(writer, path, body)
                return

            await self._send_json(writer, 404, {"ok": False, "error": f"Not found: {path}"})
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception as exc:
            log.exception("HTTP handler error: %s", exc)
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _send_html(self, writer: asyncio.StreamWriter) -> None:
        try:
            content = self.html_path.read_bytes()
        except OSError as exc:
            await self._send_json(writer, 500, {"ok": False, "error": f"Missing UI file: {exc}"})
            return
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/html; charset=utf-8\r\n"
            "Cache-Control: no-store\r\n"
            f"Content-Length: {len(content)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header + content)
        await writer.drain()

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
    ) -> None:
        reason = {
            200: "OK",
            400: "Bad Request",
            403: "Forbidden",
            404: "Not Found",
            413: "Payload Too Large",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }.get(status, "OK")
        body = json.dumps(payload).encode("utf-8")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            "Cache-Control: no-store\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header + body)
        await writer.drain()

    async def _handle_sse(self, writer: asyncio.StreamWriter) -> None:
        header = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: keep-alive\r\n\r\n"
        ).encode("ascii")
        writer.write(header)
        writer.write(f"data: {json.dumps(self.state.snapshot())}\n\n".encode("utf-8"))
        await writer.drain()

        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=4)
        self.sse_queues.add(queue)
        try:
            while not self.stop_event.is_set():
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    writer.write(msg.encode("utf-8"))
                except asyncio.TimeoutError:
                    writer.write(b": keepalive\n\n")
                await writer.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            self.sse_queues.discard(queue)

    async def _handle_api_post(
        self, writer: asyncio.StreamWriter, path: str, raw_body: bytes
    ) -> None:
        data: dict[str, Any] = {}
        if raw_body:
            try:
                data = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError:
                await self._send_json(writer, 400, {"ok": False, "error": "Invalid JSON"})
                return

        # Read-only diagnostic actions are always allowed
        if path == "/api/ping":
            ok = await self.send_can(make_ping(hash_val=WEBPANEL_HASH))
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        if path == "/api/roster":
            ok = await self.send_can(make_frame(0x20, b"lokliste", hash_val=WEBPANEL_HASH, dlc=8))
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        if path == "/api/telemetry":
            ok = await self.query_telemetry()
            await self._send_json(
                writer,
                200 if ok else 503,
                {"ok": ok, "error": None if ok else "Gleisbox not discovered yet"},
            )
            return

        if path == "/api/clear-log":
            self.state.events.clear()
            self.state.bump()
            self._schedule_broadcast()
            await self._send_json(writer, 200, {"ok": True})
            return

        # Control commands are blocked when server is launched with --read-only
        if self.state.read_only:
            await self._send_json(
                writer, 403, {"ok": False, "error": "Server is running in --read-only mode"}
            )
            return

        if path == "/api/power":
            req_state = str(data.get("state", "")).upper()
            sub_map = {"STOP": 0x00, "GO": 0x01, "HALT": 0x02}
            if req_state not in sub_map:
                await self._send_json(writer, 400, {"ok": False, "error": "state must be GO, STOP, or HALT"})
                return
            ok = await self.send_can(make_system_cmd(sub_map[req_state]))
            if ok:
                self.state.track_power = req_state
                self.state.add_event(
                    "SYSTEM", f"TX {req_state}", level="ok" if req_state == "GO" else "bad"
                )
                self.state.bump()
                self._schedule_broadcast()
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        if path == "/api/turnout":
            try:
                addr = int(data["address"])
            except (KeyError, ValueError, TypeError):
                await self._send_json(writer, 400, {"ok": False, "error": "Missing integer address"})
                return
            pos = data.get("position", "toggle")
            ok, msg = await self.throw_turnout(addr, pos)
            await self._send_json(writer, 200 if ok else 400, {"ok": ok, "message": msg})
            return

        if path == "/api/loco/speed":
            try:
                uid = int(data["uid"])
                speed = max(0, min(1000, int(data["speed"])))
            except (KeyError, ValueError, TypeError):
                await self._send_json(writer, 400, {"ok": False, "error": "uid and speed (0..1000) required"})
                return
            ok = await self.send_can(make_loco_speed_cmd(uid, speed))
            if ok:
                loco = self.state._ensure_loco(uid)
                loco.speed = speed
                loco.last_seen = time.monotonic()
                self.state.bump()
                self._schedule_broadcast()
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        if path == "/api/loco/dir":
            try:
                uid = int(data["uid"])
            except (KeyError, ValueError, TypeError):
                await self._send_json(writer, 400, {"ok": False, "error": "uid required"})
                return
            raw_dir = data.get("direction", "toggle")
            loco = self.state._ensure_loco(uid)
            if raw_dir == "toggle":
                direction = 2 if loco.direction == 1 else 1
            elif raw_dir in (1, 2):
                direction = int(raw_dir)
            else:
                await self._send_json(writer, 400, {"ok": False, "error": "direction must be 1, 2, or 'toggle'"})
                return
            ok = await self.send_can(make_loco_dir_cmd(uid, direction))
            if ok:
                loco.direction = direction
                loco.last_seen = time.monotonic()
                self.state.bump()
                self._schedule_broadcast()
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        if path == "/api/loco/func":
            try:
                uid = int(data["uid"])
                fn = int(data["fn"])
                on = bool(data["on"])
                frame = make_loco_func_cmd(uid, fn, on)
            except (KeyError, ValueError, TypeError) as exc:
                await self._send_json(writer, 400, {"ok": False, "error": str(exc)})
                return
            ok = await self.send_can(frame)
            if ok:
                loco = self.state._ensure_loco(uid)
                if on:
                    loco.funcs.add(fn)
                else:
                    loco.funcs.discard(fn)
                loco.last_seen = time.monotonic()
                self.state.bump()
                self._schedule_broadcast()
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        if path == "/api/loco/stop":
            try:
                uid = int(data["uid"])
            except (KeyError, ValueError, TypeError):
                await self._send_json(writer, 400, {"ok": False, "error": "uid required"})
                return
            ok = await self.send_can(make_system_cmd(0x03, uid=uid))
            if ok:
                loco = self.state._ensure_loco(uid)
                loco.speed = 0
                loco.last_seen = time.monotonic()
                self.state.bump()
                self._schedule_broadcast()
            await self._send_json(writer, 200 if ok else 503, {"ok": ok})
            return

        await self._send_json(writer, 404, {"ok": False, "error": f"Unknown API endpoint: {path}"})

    async def run(self) -> None:
        server = await asyncio.start_server(
            self.handle_http,
            host=self.web_host,
            port=self.web_port,
            reuse_address=True,
        )
        addrs = ", ".join(str(s.getsockname()) for s in (server.sockets or []))
        log.info("WebPanel UI listening on http://%s  (bridge=%s:%d)", addrs, self.state.host, self.state.port)
        if self.web_host == "0.0.0.0":
            log.info("Open http://127.0.0.1:%d in your browser (or http://<this-ip>:%d from LAN)", self.web_port, self.web_port)

        can_task = asyncio.create_task(self.can_loop())
        status_task = asyncio.create_task(self.status_poll_loop())
        try:
            await self.stop_event.wait()
        finally:
            log.info("Shutting down WebPanel ...")
            can_task.cancel()
            status_task.cancel()
            server.close()
            if self.can_writer is not None:
                try:
                    self.can_writer.close()
                except Exception:
                    pass
            await asyncio.gather(can_task, status_task, return_exceptions=True)
            await server.wait_closed()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Interactive Web Dashboard & SVG Track Map for the Märklin 60117 TCP CAN Bridge."
    )
    parser.add_argument("--host", default="192.168.1.160", help="Bridge IP (default: 192.168.1.160)")
    parser.add_argument("--port", type=int, default=15731, help="Bridge CAN TCP port (default: 15731)")
    parser.add_argument(
        "--status-port",
        type=int,
        default=15732,
        help="Bridge HTTP /status port (0 to disable, default: 15732)",
    )
    parser.add_argument("--web-host", default="0.0.0.0", help="Web UI bind address (default: 0.0.0.0)")
    parser.add_argument("--web-port", type=int, default=8080, help="Web UI HTTP port (default: 8080)")
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Disable all track/turnout/loco write commands on the server",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    panel = MarklinWebPanel(
        bridge_host=args.host,
        bridge_port=args.port,
        status_port=args.status_port,
        web_host=args.web_host,
        web_port=args.web_port,
        read_only=args.read_only,
    )

    async def runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, panel.stop_event.set)
            except NotImplementedError:
                pass
        await panel.run()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
