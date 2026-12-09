#!/usr/bin/env python3
"""Pure-stdlib Web Dashboard for the Märklin 60117 TCP CAN Bridge.

Connects to bridge.py (TCP :15731 + optional HTTP /status :15732) and serves
an interactive SVG layout map & locomotive controller over HTTP + SSE.

Note: Track power, MS2 locomotive roster/throttle, telemetry, and live CAN
events work automatically on any layout. The bundled SVG schematic in
webpanel.html and W1..W5 DCC defaults (DEFAULT_TURNOUTS in can_state.py) are a
demo/template tailored to the author's WinterWonderland layout — customize them
to match your own track plan.

Zero external Python packages required — Python standard library only.

Usage:
    python webpanel.py --host 192.168.1.160
    python webpanel.py --host 192.168.1.160 --web-host 0.0.0.0 --web-port 8080
    python webpanel.py --host 192.168.1.160 --read-only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import signal
import socket
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from can_frame import FRAME_LEN, CanFrame, make_ping
from can_state import (
    DCC_TURNOUT_BASE,
    DEFAULT_TURNOUTS,
    MM2_TURNOUT_BASE,
    CanLayoutState,
    ConfigStream,
    DeviceInfo,
    LocoInfo,
    TurnoutInfo,
    decode_track_proto,
    make_accessory_cmd as _make_accessory_cmd,
    make_loco_dir_cmd as _make_loco_dir_cmd,
    make_loco_func_cmd as _make_loco_func_cmd,
    make_loco_speed_cmd as _make_loco_speed_cmd,
    make_lokliste_request as _make_lokliste_request,
    make_status_query as _make_status_query,
    make_system_cmd as _make_system_cmd,
    make_system_query as _make_system_query,
)

# Distinct CAN hash so webpanel.py and mbviewer.py (0x4712) can coexist cleanly
WEBPANEL_HASH = 0x4713

WEB_MANIFEST_BYTES = json.dumps(
    {
        "name": "Märklin 60117 Control Panel",
        "short_name": "Märklin",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b1018",
        "theme_color": "#0b1018",
        "icons": [
            {
                "src": "/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    },
    ensure_ascii=False,
    indent=2,
).encode("utf-8")

APP_ICON_SVG_BYTES = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    '<rect width="128" height="128" rx="28" fill="#0b1018"/>'
    '<rect x="10" y="10" width="108" height="108" rx="20" fill="#131b26" stroke="#253447" stroke-width="4"/>'
    '<path d="M26 78 H102" stroke="#94a3b8" stroke-width="8" stroke-linecap="round"/>'
    '<path d="M52 78 C66 78 72 52 96 52" fill="none" stroke="#22c55e" stroke-width="8" stroke-linecap="round"/>'
    '<circle cx="52" cy="78" r="9" fill="#0b1018" stroke="#38bdf8" stroke-width="4"/>'
    '<circle cx="96" cy="52" r="6" fill="#22c55e"/>'
    '<circle cx="102" cy="78" r="5" fill="#94a3b8"/>'
    "</svg>"
).encode("utf-8")

log = logging.getLogger("webpanel")


# --- CAN command builders (bound to WEBPANEL_HASH by default) ---
def make_system_cmd(subcmd: int, uid: int = 0, hash_val: int = WEBPANEL_HASH) -> bytes:
    return _make_system_cmd(subcmd, uid=uid, hash_val=hash_val)


def make_status_query(uid: int, channel: int, hash_val: int = WEBPANEL_HASH) -> bytes:
    return _make_status_query(uid, channel, hash_val=hash_val)


def make_accessory_cmd(
    uid: int, position: int, power: int, hash_val: int = WEBPANEL_HASH
) -> bytes:
    return _make_accessory_cmd(uid, position, power, hash_val=hash_val)


def make_loco_speed_cmd(uid: int, speed: int, hash_val: int = WEBPANEL_HASH) -> bytes:
    return _make_loco_speed_cmd(uid, speed, hash_val=hash_val)


def make_loco_dir_cmd(uid: int, direction: int, hash_val: int = WEBPANEL_HASH) -> bytes:
    return _make_loco_dir_cmd(uid, direction, hash_val=hash_val)


def make_loco_func_cmd(
    uid: int, fn: int, on: bool, hash_val: int = WEBPANEL_HASH
) -> bytes:
    return _make_loco_func_cmd(uid, fn, on, hash_val=hash_val)


class WebPanelState(CanLayoutState):
    """JSON-serializable CAN layout state built on shared CanLayoutState."""

    def __init__(self, host: str, port: int, status_port: int, read_only: bool = False) -> None:
        super().__init__(host, port, default_loco_direction=1, event_maxlen=250)
        self.status_port = status_port
        self.read_only = read_only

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
        await self.send_can(_make_system_query(hash_val=WEBPANEL_HASH))
        if include_roster:
            await asyncio.sleep(0.3)
            await self.send_can(_make_lokliste_request(hash_val=WEBPANEL_HASH))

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

            if method == "GET" and path == "/manifest.webmanifest":
                await self._send_bytes(
                    writer,
                    200,
                    "application/manifest+json; charset=utf-8",
                    WEB_MANIFEST_BYTES,
                    cache_control="public, max-age=3600",
                )
                return

            if method == "GET" and path == "/icon.svg":
                await self._send_bytes(
                    writer,
                    200,
                    "image/svg+xml; charset=utf-8",
                    APP_ICON_SVG_BYTES,
                    cache_control="public, max-age=86400",
                )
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

    async def _send_bytes(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        content_type: str,
        body: bytes,
        cache_control: str = "no-store",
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
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Cache-Control: {cache_control}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(header + body)
        await writer.drain()

    async def _send_html(self, writer: asyncio.StreamWriter) -> None:
        try:
            content = self.html_path.read_bytes()
        except OSError as exc:
            await self._send_json(writer, 500, {"ok": False, "error": f"Missing UI file: {exc}"})
            return
        await self._send_bytes(writer, 200, "text/html; charset=utf-8", content)

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        await self._send_bytes(writer, status, "application/json; charset=utf-8", body)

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
            ok = await self.send_can(_make_lokliste_request(hash_val=WEBPANEL_HASH))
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
    parser.add_argument(
        "--log-file",
        default=None,
        help="Write rotating logs to a file (e.g. /run/marklin-webpanel/webpanel.log in RAM)",
    )
    parser.add_argument(
        "--log-max-bytes",
        type=int,
        default=1_048_576,
        help="Max size in bytes per log file before rotating (default: 1048576, keeps 1 backup)",
    )
    args = parser.parse_args()

    handlers: list[logging.Handler] | None = None
    datefmt = "%H:%M:%S"
    if args.log_file:
        handlers = [
            logging.handlers.RotatingFileHandler(
                args.log_file,
                maxBytes=args.log_max_bytes,
                backupCount=1,
                encoding="utf-8",
            )
        ]
        datefmt = "%Y-%m-%d %H:%M:%S"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt=datefmt,
        handlers=handlers,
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
