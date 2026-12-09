"""Shared pure-stdlib Märklin CAN layout state machine and command builders.

Used by both mbviewer.py (ANSI terminal dashboard) and webpanel.py (HTTP/SSE web
dashboard) so protocol decoding, lokliste reassembly, MFX handling, and turnout
state live in one single source of truth — while bridge.py stays a minimal raw
13-byte CAN pipe.
"""

from __future__ import annotations

import collections
import time
from dataclasses import dataclass, field
from typing import Any

from can_frame import (
    CMD_NAMES,
    DEVICE_TYPES,
    SYSTEM_SUBCMD_NAMES,
    CanFrame,
    make_frame,
)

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


# --- CAN command builders ---
def make_system_cmd(subcmd: int, uid: int = 0, *, hash_val: int = 0x4711) -> bytes:
    return make_frame(0x00, uid.to_bytes(4, "big") + bytes([subcmd]), hash_val=hash_val, dlc=5)


def make_system_query(*, hash_val: int = 0x4711) -> bytes:
    """Read-only track power / system status query (CMD 0x00, DLC=4)."""
    return make_frame(0x00, b"\x00\x00\x00\x00", hash_val=hash_val, dlc=4)


def make_status_query(uid: int, channel: int, *, hash_val: int = 0x4711) -> bytes:
    """Query a Gleisbox telemetry channel (CMD 0x00, subcmd 0x0B, DLC=6)."""
    payload = uid.to_bytes(4, "big") + bytes([0x0B, channel & 0xFF])
    return make_frame(0x00, payload, hash_val=hash_val, dlc=6)


def make_lokliste_request(*, hash_val: int = 0x4711) -> bytes:
    """Request the MS2 locomotive roster (CMD 0x20, 'lokliste')."""
    return make_frame(0x20, b"lokliste", hash_val=hash_val, dlc=8)


def make_accessory_cmd(
    uid: int, position: int, power: int, *, hash_val: int = 0x4711
) -> bytes:
    payload = uid.to_bytes(4, "big") + bytes([position & 0xFF, power & 0xFF])
    return make_frame(0x0B, payload, hash_val=hash_val, dlc=6)


def make_loco_speed_cmd(uid: int, speed: int, *, hash_val: int = 0x4711) -> bytes:
    clamped = max(0, min(1000, int(speed)))
    payload = uid.to_bytes(4, "big") + clamped.to_bytes(2, "big")
    return make_frame(0x04, payload, hash_val=hash_val, dlc=6)


def make_loco_dir_cmd(uid: int, direction: int, *, hash_val: int = 0x4711) -> bytes:
    # 1 = FWD, 2 = REV, 3 = toggle
    if direction not in (1, 2, 3):
        raise ValueError(f"Invalid direction: {direction}")
    payload = uid.to_bytes(4, "big") + bytes([direction])
    return make_frame(0x05, payload, hash_val=hash_val, dlc=5)


def make_loco_func_cmd(
    uid: int, fn: int, on: bool, *, hash_val: int = 0x4711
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


# --- Shared live state dataclasses ---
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
    direction: int = 0  # 0=unknown, 1=FWD, 2=REV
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


class CanLayoutState:
    """Shared Märklin CAN bus state machine (devices, locos, turnouts, telemetry)."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        default_loco_direction: int = 0,
        event_maxlen: int = 250,
    ) -> None:
        self.host = host
        self.port = port
        self._default_loco_direction = default_loco_direction

        self.started_at = time.monotonic()
        self.connected = False
        self.connected_at = 0.0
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
        self.events: collections.deque[Any] = collections.deque(maxlen=event_maxlen)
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

    def on_roster_loaded(self, count: int) -> None:
        """Hook called after a lokliste stream finishes parsing."""

    def rx_rate(self, now: float) -> float:
        cutoff = now - 5.0
        while self.rx_times and self.rx_times[0] < cutoff:
            self.rx_times.popleft()
        return round(len(self.rx_times) / 5.0, 1)

    def upstream_up(self, now: float) -> bool | None:
        """Return upstream 60117 TCP state from /status, or None if unavailable."""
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
            loco = LocoInfo(
                uid=uid,
                name=f"Loco 0x{uid:04X}",
                direction=self._default_loco_direction,
            )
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
                            uid=cur_uid,
                            name=cur_name,
                            direction=self._default_loco_direction,
                            roster_idx=idx,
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
            self.on_roster_loaded(len(self.locos))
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
                    "SYSTEM",
                    f"{tag} {sub_name} uid=0x{uid:08X}",
                    level="info",
                    chatter=not f.response,
                )
            return

        # MFX discovery / bind / verify (0x01, 0x02, 0x03)
        if cmd == 0x01:
            mfxuid = int.from_bytes(data[0:4], "big")
            bits = data[4] if f.dlc >= 5 else 0
            self.add_event(
                "MFX-?", f"discovery 0x{mfxuid:08X} bits={bits} (dlc={f.dlc})", level="dim", chatter=True
            )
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
            sid = int.from_bytes(data[4:6], "big")
            self.add_event("MFX-V", f"verify sid={sid}", level="dim", chatter=True)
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

        # CONFIG REQUEST (0x20)
        if cmd == 0x20:
            name = data[: min(f.dlc, 8)].rstrip(b"\x00").decode("ascii", errors="replace")
            if not f.response:
                self.add_event("CONFIG", f"REQ '{name}'", level="dim", chatter=True)
            return

        # Fallback for any other CAN command
        cmd_name = CMD_NAMES.get(cmd, f"0x{cmd:02X}")
        self.add_event(
            cmd_name[:6],
            f"{'RESP' if f.response else 'REQ'} {data[: min(f.dlc, 8)].hex(' ')}",
            level="dim",
            chatter=True,
        )
