#!/usr/bin/env python3
"""Live ANSI/VT100 terminal dashboard for the Märklin 60117 TCP CAN Bridge.

Pure Python standard library — zero external pip packages required.
Connects directly to bridge.py (e.g. 192.168.1.160:15731) over TCP and displays:
  - Bridge link status, track power (GO / STOP / HALT), and frame rate
  - Auto-discovered CAN bus devices with live heartbeat timers
  - Live locomotive roster (from MS2 lokliste) with animated speed bars,
    direction arrows, and active function badges
  - DCC turnout state strip (addresses 1-5 by default)
  - Color-coded scrolling CAN event log (with optional PING filter)

Usage:
    python mbviewer.py --host 192.168.1.160
    python mbviewer.py --host 192.168.1.160 --control
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import socket
import sys
import threading
import time
import unicodedata
import urllib.request
from dataclasses import dataclass

from can_frame import iter_frames, make_ping
from can_state import (
    DCC_TURNOUT_BASE,
    MM2_TURNOUT_BASE,
    CanLayoutState,
    ConfigStream,
    DeviceInfo,
    LocoInfo,
    TurnoutInfo,
    decode_track_proto,
    make_accessory_cmd as _make_accessory_cmd,
    make_lokliste_request as _make_lokliste_request,
    make_system_cmd as _make_system_cmd,
    make_system_query as _make_system_query,
)

# Choose a distinct hash for our viewer so it never collides with MS2/60667/Gleisbox
VIEWER_HASH = 0x4712

# --- ANSI escape codes ---
ESC = "\x1b"
RESET = f"{ESC}[0m"
BOLD = f"{ESC}[1m"
DIM = f"{ESC}[2m"

FG_BLACK = f"{ESC}[30m"
FG_RED = f"{ESC}[91m"
FG_GREEN = f"{ESC}[92m"
FG_YELLOW = f"{ESC}[93m"
FG_BLUE = f"{ESC}[94m"
FG_MAGENTA = f"{ESC}[95m"
FG_CYAN = f"{ESC}[96m"
FG_WHITE = f"{ESC}[97m"
FG_GRAY = f"{ESC}[90m"

BG_RED = f"{ESC}[41m"
BG_GREEN = f"{ESC}[42m"
BG_YELLOW = f"{ESC}[43m"
BG_BLUE = f"{ESC}[44m"
BG_GRAY = f"{ESC}[100m"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def char_width(ch: str) -> int:
    """Terminal display column width of a single character (handles emojis & CJK)."""
    cp = ord(ch)
    if cp < 32 or (0x7F <= cp < 0xA0):
        return 0
    if unicodedata.combining(ch) or cp in (0xFE0E, 0xFE0F, 0x200D):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    if 0x1F300 <= cp <= 0x1FAFF:
        return 2
    return 1


def vis_len(text: str) -> int:
    """Visible display width in terminal columns, excluding ANSI escape codes."""
    clean = ANSI_RE.sub("", text)
    return sum(char_width(ch) for ch in clean)


def pad_or_trim(text: str, width: int) -> str:
    """Pad with spaces or trim ANSI-styled text to an exact visible column width."""
    if width <= 0:
        return ""
    vlen = vis_len(text)
    if vlen == width:
        return text
    if vlen < width:
        return text + (" " * (width - vlen))
    # Trim while preserving ANSI codes and respecting 2-column emojis
    out: list[str] = []
    seen = 0
    i = 0
    target = max(0, width - 1)
    while i < len(text):
        m = ANSI_RE.match(text, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        ch = text[i]
        w = char_width(ch)
        if seen + w <= target:
            out.append(ch)
            seen += w
        else:
            if width >= 1:
                out.append("…")
                seen += 1
            break
        i += 1
    if seen < width:
        out.append(" " * (width - seen))
    out.append(RESET)
    return "".join(out)


def fmt_age(ts: float, now: float) -> str:
    if ts <= 0:
        return "never"
    dt = max(0.0, now - ts)
    if dt < 60:
        return f"{dt:4.1f}s"
    mins, secs = divmod(int(dt), 60)
    if mins < 60:
        return f"{mins}m{secs:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m"


def fmt_uptime(start: float, now: float) -> str:
    secs = max(0, int(now - start))
    hrs, rem = divmod(secs, 3600)
    mins, secs = divmod(rem, 60)
    if hrs:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _supports_emoji() -> bool:
    """Detect whether the terminal supports color emojis (DirectWrite / modern TTY)."""
    if sys.platform != "win32":
        return True
    return bool(
        os.environ.get("WT_SESSION")
        or os.environ.get("TERM_PROGRAM") in ("vscode", "WezTerm", "Alacritty")
        or os.environ.get("ConEmuPID")
    )


# --- Platform terminal helpers (pure stdlib) ---
class TerminalIO:
    """Handles VT100 activation, UTF-8 codepage, alternate screen, and keypresses."""

    def __init__(self) -> None:
        self._is_win = sys.platform == "win32"
        self._win_old_out_cp: int | None = None
        self._win_old_in_cp: int | None = None
        self._posix_fd: int | None = None
        self._posix_old_attrs = None
        self._active = False

    def __enter__(self) -> "TerminalIO":
        if self._is_win:
            self._enable_windows_vt_and_utf8()

        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

        if not self._is_win:
            import termios
            import tty

            if sys.stdin.isatty():
                self._posix_fd = sys.stdin.fileno()
                self._posix_old_attrs = termios.tcgetattr(self._posix_fd)
                tty.setcbreak(self._posix_fd)

        # Enter alternate screen buffer, hide cursor, clear screen
        sys.stdout.write(f"{ESC}[?1049h{ESC}[?25l{ESC}[2J{ESC}[H")
        sys.stdout.flush()
        self._active = True
        return self

    def __exit__(self, *_exc) -> None:
        if self._active:
            sys.stdout.write(f"{RESET}{ESC}[?25h{ESC}[?1049l")
            sys.stdout.flush()
            self._active = False
        if self._is_win:
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32
                if self._win_old_out_cp:
                    kernel32.SetConsoleOutputCP(self._win_old_out_cp)
                if self._win_old_in_cp:
                    kernel32.SetConsoleCP(self._win_old_in_cp)
            except Exception:
                pass
        elif self._posix_fd is not None and self._posix_old_attrs is not None:
            import termios

            termios.tcsetattr(self._posix_fd, termios.TCSADRAIN, self._posix_old_attrs)

    def _enable_windows_vt_and_utf8(self) -> None:
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            self._win_old_out_cp = kernel32.GetConsoleOutputCP()
            self._win_old_in_cp = kernel32.GetConsoleCP()
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)

            STD_OUTPUT_HANDLE = -11
            ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
        except Exception:
            pass

    def poll_key(self) -> str | None:
        """Return a single pressed character if available, else None."""
        if self._is_win:
            import msvcrt

            if not msvcrt.kbhit():
                return None
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                # Discard extended key second byte (arrows, F-keys)
                if msvcrt.kbhit():
                    msvcrt.getwch()
                return None
            return ch
        else:
            if self._posix_fd is None:
                return None
            r, _, _ = select.select([sys.stdin], [], [], 0)
            if not r:
                return None
            return sys.stdin.read(1)


# --- Terminal glyph themes & ANSI state wrapper ---
@dataclass(frozen=True)
class GlyphSet:
    tl: str
    tr: str
    bl: str
    br: str
    h: str
    v: str
    bar_full: str
    bar_empty: str
    dot: str
    ok: str
    bad: str
    warn: str
    unk: str
    fire: str
    fwd: str
    rev: str
    dash: str
    straight: str
    diverge: str
    ellipsis: str
    title: str


GLYPHS_EMOJI = GlyphSet(
    tl="╭", tr="╮", bl="╰", br="╯", h="─", v="│",
    bar_full="█", bar_empty="░", dot="●",
    ok="🟢", bad="🔴", warn="🟡", unk="😵", fire="🔥",
    fwd="▶", rev="◀", dash="—", straight="↑ STR", diverge="↱ DIV",
    ellipsis="…", title="🚂 Märklin 60117 CAN Monitor",
)

# 100% IBM CP437 / Consolas / Lucida Console safe (zero '?' in classic Windows conhost.exe)
GLYPHS_CLASSIC = GlyphSet(
    tl="┌", tr="┐", bl="└", br="┘", h="─", v="│",
    bar_full="█", bar_empty="░", dot="■",
    ok="*", bad="■", warn="!", unk="?", fire="!",
    fwd=">", rev="<", dash="-", straight="STR", diverge="DIV",
    ellipsis=".", title="Märklin 60117 CAN Monitor",
)

GLYPHS_ASCII = GlyphSet(
    tl="+", tr="+", bl="+", br="+", h="-", v="|",
    bar_full="#", bar_empty="-", dot="*",
    ok="*", bad="X", warn="!", unk="?", fire="!",
    fwd=">", rev="<", dash="-", straight="STR", diverge="DIV",
    ellipsis=".", title="Marklin 60117 CAN Monitor",
)


def _select_glyphs(style: str | None) -> GlyphSet:
    if style == "emoji":
        return GLYPHS_EMOJI
    if style == "classic":
        return GLYPHS_CLASSIC
    if style == "ascii":
        return GLYPHS_ASCII
    return GLYPHS_EMOJI if _supports_emoji() else GLYPHS_CLASSIC


_KIND_COLORS = {
    "FOUND": FG_CYAN,
    "ROSTER": FG_CYAN,
    "MFX": f"{FG_CYAN}{BOLD}",
    "LINK": FG_GREEN,
    "SPEED": FG_GREEN,
    "DIR": FG_CYAN,
    "FUNC": FG_YELLOW,
    "L-STOP": FG_YELLOW,
    "SWITCH": FG_MAGENTA,
    "PROTO": FG_BLUE,
    "TELEM": FG_BLUE,
    "CONFIG": FG_BLUE,
    "ALERT": f"{FG_RED}{BOLD}",
}


class LayoutState(CanLayoutState):
    """ANSI terminal dashboard state built on shared CanLayoutState."""

    def __init__(
        self, host: str, port: int, control_enabled: bool, style: str | None = None
    ) -> None:
        super().__init__(host, port, default_loco_direction=0, event_maxlen=400)
        self.control_enabled = control_enabled
        self.glyphs = _select_glyphs(style)
        self.clean_feed = True
        self.status_banner = ""
        self.status_banner_until = 0.0

    def set_banner(self, msg: str, duration: float = 3.0) -> None:
        self.status_banner = msg
        self.status_banner_until = time.monotonic() + duration

    def on_roster_loaded(self, count: int) -> None:
        self.set_banner(f"Synced MS2 roster ({count} locos)")

    def add_event(
        self, kind: str, message: str = "", *, level: str = "info", chatter: bool = False
    ) -> None:
        ts = time.strftime("%H:%M:%S")
        if level == "bad":
            color = f"{FG_RED}{BOLD}"
        elif level == "warn":
            color = FG_YELLOW
        elif level == "dim":
            color = FG_GRAY
        else:
            color = _KIND_COLORS.get(kind, FG_GRAY)
        text = f"{color}{kind:<6s}{RESET} {message}" if message else kind
        self.events.append((ts, text, chatter))


# --- Renderer ---
def box_top(title: str, width: int, g: GlyphSet, accent: str = FG_CYAN) -> str:
    label = f" {BOLD}{title}{RESET}{accent} "
    label_vis = vis_len(title) + 2
    rem = max(0, width - 3 - label_vis)
    return f"{accent}{g.tl}{g.h}{label}{g.h * rem}{g.tr}{RESET}"


def box_line(content: str, width: int, g: GlyphSet, accent: str = FG_CYAN) -> str:
    inner = max(0, width - 4)
    return f"{accent}{g.v}{RESET} {pad_or_trim(content, inner)} {accent}{g.v}{RESET}"


def box_bottom(width: int, g: GlyphSet, accent: str = FG_CYAN) -> str:
    return f"{accent}{g.bl}{g.h * max(0, width - 2)}{g.br}{RESET}"


def render_speed_bar(speed: int, g: GlyphSet, bar_width: int = 18) -> str:
    ratio = max(0.0, min(1.0, speed / 1000.0))
    filled = int(round(ratio * bar_width))
    empty = bar_width - filled
    if speed == 0:
        color = FG_GRAY
    elif ratio < 0.65:
        color = FG_GREEN
    elif ratio < 0.85:
        color = FG_YELLOW
    else:
        color = FG_RED
    return f"{color}{g.bar_full * filled}{FG_GRAY}{g.bar_empty * empty}{RESET}"


def render_dashboard(state: LayoutState, now: float) -> str:
    term = shutil.get_terminal_size((100, 30))
    # Keep strictly < term.columns so VT100 delayed-wrap + ESC[K never erases the right border,
    # and cap at 112 cols so widescreen terminals stay compact and readable.
    width = min(max(64, term.columns - 1), 112)
    height = max(18, term.lines)
    g = state.glyphs

    lines: list[str] = []

    # --- 1. Header Bar ---
    up = state.upstream_up(now)
    if not state.connected:
        link_badge = f"{BG_RED}{FG_WHITE}{BOLD} {g.bad} RECONNECTING {RESET}"
    elif up is False:
        link_badge = f"{BG_YELLOW}{FG_BLACK} {g.warn} 60117 DOWN {RESET}"
    else:
        link_badge = f"{BG_GREEN}{FG_WHITE}{BOLD} {g.ok} LINK UP {RESET}"

    effective_pwr = "UNKNOWN" if (not state.connected or up is False) else state.track_power
    if effective_pwr == "GO":
        pwr_badge = f"{BG_GREEN}{FG_WHITE}{BOLD} {g.ok} TRACK GO {RESET}"
    elif effective_pwr == "STOP":
        pwr_badge = f"{BG_RED}{FG_WHITE}{BOLD} {g.bad} TRACK STOP {RESET}"
    elif effective_pwr == "HALT":
        pwr_badge = f"{BG_YELLOW}{FG_BLACK} {g.warn} TRACK HALT {RESET}"
    elif effective_pwr == "OVERLOAD":
        pwr_badge = f"{BG_RED}{FG_WHITE}{BOLD} {g.fire} OVERLOAD {RESET}"
    else:
        pwr_badge = f"{BG_GRAY}{FG_WHITE} {g.unk} TRACK ??? {RESET}"

    mode_badge = (
        f"{FG_YELLOW}[CONTROL]{RESET}" if state.control_enabled else f"{FG_GRAY}[MONITOR]{RESET}"
    )

    lines.append(box_top(g.title, width, g, FG_CYAN))
    header_l1 = (
        f"{link_badge} {pwr_badge}  "
        f"{FG_WHITE}{state.host}:{state.port}{RESET}  "
        f"{mode_badge}"
    )
    proto_str = decode_track_proto(state.track_proto) if state.track_proto is not None else g.dash
    telem_parts = []
    if 1 in state.telemetry:
        telem_parts.append(f"I=0x{state.telemetry[1]:04X}")
    if 3 in state.telemetry:
        telem_parts.append(f"U=0x{state.telemetry[3]:04X}")
    if 4 in state.telemetry:
        telem_parts.append(f"T=0x{state.telemetry[4]:04X}")
    telem_str = f"  {FG_GRAY}{g.v}{RESET}  Telem: {' '.join(telem_parts)}" if telem_parts else ""
    header_l2 = (
        f"{FG_GRAY}Uptime:{RESET} {fmt_uptime(state.started_at, now)}  "
        f"{FG_GRAY}{g.v}{RESET}  {FG_GRAY}RX:{RESET} {state.rx_count} ({state.rx_rate(now):.1f}/s)  "
        f"{FG_GRAY}TX:{RESET} {state.tx_count}  "
        f"{FG_GRAY}{g.v}{RESET}  {FG_GRAY}Proto:{RESET} {proto_str}"
        f"{telem_str}"
    )
    lines.append(box_line(header_l1, width, g, FG_CYAN))
    lines.append(box_line(header_l2, width, g, FG_CYAN))
    lines.append(box_bottom(width, g, FG_CYAN))

    # --- 1b. Two-Leg Pi Bridge Health (from optional HTTP /status) ---
    bs = state.bridge_status
    if bs and (now - state.bridge_status_ts) < 10.0:
        b_ver = bs.get("version", "?")
        b_up = int(bs.get("uptime_sec", 0))
        b_up_str = fmt_uptime(now - b_up, now)
        m_leg = bs.get("marklin", {})
        l_leg = bs.get("lan", {})

        m_iface = m_leg.get("interface", "wlan0")
        m_st = m_leg.get("status", "UNKNOWN")
        m_icon = f"{FG_GREEN}{g.ok}{RESET}" if m_st == "UP" else (f"{FG_RED}{g.bad}{RESET}" if m_st == "DOWN" else f"{FG_YELLOW}{g.unk}{RESET}")
        m_ssid = f" ({m_leg['ssid']})" if m_leg.get("ssid") else ""
        m_ip = m_leg.get("ip") or "N/A"
        up_ok = m_leg.get("upstream_connected", False)
        up_txt = f"{FG_GREEN}{g.ok} UP{RESET}" if up_ok else f"{FG_RED}{g.bad} DOWN{RESET}"
        m_rx = m_leg.get("frames_rx", 0)
        m_tx = m_leg.get("frames_tx", 0)

        l_iface = l_leg.get("interface", "eth0")
        l_st = l_leg.get("status", "UNKNOWN")
        l_icon = f"{FG_GREEN}{g.ok}{RESET}" if l_st == "UP" else (f"{FG_RED}{g.bad}{RESET}" if l_st == "DOWN" else f"{FG_YELLOW}{g.unk}{RESET}")
        l_ip = l_leg.get("ip") or state.host
        clients = l_leg.get("clients", [])
        # Show unique client IPs cleanly
        client_ips = list(dict.fromkeys(c.split(":")[0] for c in clients))
        clients_str = ", ".join(client_ips[:4]) + (f" +{len(client_ips) - 4}" if len(client_ips) > 4 else "")

        lines.append(box_top(f"Bridge Health (v{b_ver} | up {b_up_str})", width, g, FG_YELLOW))
        lines.append(
            box_line(
                f"{BOLD}{m_iface}:{RESET} {m_icon} {m_st}{m_ssid}  "
                f"{FG_GRAY}{m_ip}->{m_leg.get('target_ip', '?')}{RESET}  "
                f"60117: {up_txt}  "
                f"{FG_GRAY}RX:{m_rx} TX:{m_tx}{RESET}",
                width,
                g,
                FG_YELLOW,
            )
        )
        lines.append(
            box_line(
                f"{BOLD}{l_iface}:{RESET}  {l_icon} {l_st}  "
                f"{FG_GRAY}{l_ip}:{l_leg.get('listen_port', 15731)}{RESET}  "
                f"Clients ({len(clients)}): {FG_CYAN}{clients_str or 'none'}{RESET}",
                width,
                g,
                FG_YELLOW,
            )
        )
        lines.append(box_bottom(width, g, FG_YELLOW))

    # --- 2. CAN Bus Devices ---
    lines.append(box_top(f"CAN Bus Devices ({len(state.devices)})", width, g, FG_BLUE))
    if not state.devices:
        msg = (
            f"{FG_YELLOW}Waiting for PING replies... (press 'p' to ping){RESET}"
            if state.connected
            else f"{FG_RED}{state.conn_error or 'Connecting to bridge...'}{RESET}"
        )
        lines.append(box_line(msg, width, g, FG_BLUE))
    else:
        for dev in sorted(state.devices.values(), key=lambda d: (d.dev_type, d.uid)):
            age = now - dev.last_seen
            dot = f"{FG_GREEN}{g.dot}{RESET}" if age < 30 else f"{FG_YELLOW}{g.dot}{RESET}"
            ver = f"v{dev.ver_hi}.{dev.ver_lo}"
            row = (
                f"{dot} {BOLD}{dev.name:<22s}{RESET} "
                f"{FG_CYAN}{ver:<7s}{RESET} "
                f"{FG_GRAY}uid=0x{dev.uid:08X}  hash=0x{dev.hash_val:04X}  "
                f"seen {fmt_age(dev.last_seen, now)} ago{RESET}"
            )
            lines.append(box_line(row, width, g, FG_BLUE))
    lines.append(box_bottom(width, g, FG_BLUE))

    # --- 3. Locomotives ---
    sorted_locos = sorted(
        state.locos.values(),
        key=lambda l: (0 if l.speed > 0 else 1, l.roster_idx, l.uid),
    )
    lines.append(box_top(f"Locomotives ({len(sorted_locos)})", width, g, FG_GREEN))
    if not sorted_locos:
        lines.append(
            box_line(
                f"{FG_GRAY}No locos yet - press 'r' to pull MS2 lokliste or drive a loco.{RESET}",
                width,
                g,
                FG_GREEN,
            )
        )
    else:
        # Cap visible loco rows on shorter terminals so Turnouts + Live Feed + Footer always fit
        # Reserve: 1 (loco bottom) + 3 (turnouts) + 4 (min feed) + 1 (footer) = 9
        max_locos = max(1, min(len(sorted_locos), height - len(lines) - 9))
        bar_w = 18 if width >= 88 else 12
        for loco in sorted_locos[:max_locos]:
            if loco.direction == 1:
                dir_txt = f"{FG_CYAN}{g.fwd} FWD{RESET}"
            elif loco.direction == 2:
                dir_txt = f"{FG_MAGENTA}{g.rev} REV{RESET}"
            else:
                dir_txt = f"{FG_GRAY}. ---{RESET}"

            pct = loco.speed / 10.0
            bar = render_speed_bar(loco.speed, g, bar_w)
            fn_badges = " ".join(
                f"{BG_YELLOW}{FG_BLACK} F{fn} {RESET}" for fn in sorted(loco.funcs)
            )
            name_style = f"{BOLD}{FG_WHITE}" if loco.speed > 0 or loco.funcs else FG_WHITE
            row = (
                f"{name_style}{loco.name[:16]:<16s}{RESET} "
                f"{FG_GRAY}0x{loco.uid:04X}{RESET} "
                f"{dir_txt}  {bar} {pct:5.1f}%  {fn_badges}"
            )
            lines.append(box_line(row, width, g, FG_GREEN))
        if len(sorted_locos) > max_locos:
            lines.append(
                box_line(
                    f"{FG_GRAY}... and {len(sorted_locos) - max_locos} more locos{RESET}",
                    width,
                    g,
                    FG_GREEN,
                )
            )
    lines.append(box_bottom(width, g, FG_GREEN))

    # --- 4. DCC Turnouts ---
    lines.append(box_top("Turnouts (DCC 1-5)", width, g, FG_MAGENTA))
    chips: list[str] = []
    for t in sorted(state.turnouts.values(), key=lambda x: (x.proto, x.address)):
        if t.position is None:
            chip = f"{FG_GRAY}[#{t.address} {g.dash}]{RESET}"
        elif t.position == 1:
            style = f"{BG_GREEN}{FG_BLACK}{BOLD}" if t.energized else f"{FG_GREEN}{BOLD}"
            chip = f"{style}[#{t.address} {g.straight}]{RESET}"
        else:
            style = f"{BG_YELLOW}{FG_BLACK}{BOLD}" if t.energized else f"{FG_YELLOW}{BOLD}"
            chip = f"{style}[#{t.address} {g.diverge}]{RESET}"
        chips.append(chip)
    lines.append(box_line("  ".join(chips), width, g, FG_MAGENTA))
    lines.append(box_bottom(width, g, FG_MAGENTA))

    # --- 5. Live CAN Event Log (fills remaining height) ---
    # Reserve: 2 (feed top+bottom) + 1 (footer) = 3
    log_rows = max(1, height - len(lines) - 3)

    filter_note = "clean view" if state.clean_feed else "all frames"
    lines.append(box_top(f"Live CAN Feed ({filter_note})", width, g, FG_GRAY))
    visible_events = [
        (ts, txt)
        for ts, txt, is_chatter in state.events
        if not (state.clean_feed and is_chatter)
    ]
    tail = visible_events[-log_rows:]
    for ts, txt in tail:
        lines.append(box_line(f"{FG_GRAY}{ts}{RESET} {txt}", width, g, FG_GRAY))
    for _ in range(log_rows - len(tail)):
        lines.append(box_line("", width, g, FG_GRAY))
    lines.append(box_bottom(width, g, FG_GRAY))

    # --- 6. Footer / Hotkeys ---
    if state.status_banner and now < state.status_banner_until:
        footer = f" {BG_BLUE}{FG_WHITE}{BOLD} {state.status_banner} {RESET}"
    else:
        keys = [
            f"{BOLD}p{RESET}:Ping",
            f"{BOLD}r{RESET}:Roster",
            f"{BOLD}f{RESET}:{'All Frames' if state.clean_feed else 'Clean View'}",
            f"{BOLD}c{RESET}:Clear",
        ]
        if state.control_enabled:
            keys.extend(
                [
                    f"{FG_GREEN}{BOLD}g{RESET}:GO",
                    f"{FG_RED}{BOLD}Space{RESET}:STOP",
                    f"{FG_MAGENTA}{BOLD}1-5{RESET}:Turnouts",
                ]
            )
        else:
            keys.append(f"{FG_GRAY}(pass --control for GO/STOP/1-5){RESET}")
        keys.append(f"{BOLD}q{RESET}:Quit")
        footer = " " + "  ".join(keys)
    lines.append(pad_or_trim(footer, width))

    # Clip strictly to terminal height and draw in a single write
    rendered = "\r\n".join(line + f"{ESC}[K" for line in lines[:height])
    return f"{ESC}[H{rendered}{ESC}[J"


# --- Main TCP + UI loop ---
def send_frame(sock: socket.socket | None, state: LayoutState, frame: bytes) -> bool:
    if sock is None or not state.connected:
        state.set_banner("Not connected to bridge!")
        return False
    try:
        sock.sendall(frame)
        state.tx_count += 1
        return True
    except OSError as exc:
        state.conn_error = str(exc)
        state.connected = False
        return False


def make_system_cmd(subcmd: int, uid: int = 0) -> bytes:
    return _make_system_cmd(subcmd, uid=uid, hash_val=VIEWER_HASH)


def make_accessory_cmd(uid: int, position: int, power: int) -> bytes:
    return _make_accessory_cmd(uid, position, power, hash_val=VIEWER_HASH)


def _start_status_poller(
    state: LayoutState, host: str, status_port: int, stop_flag: threading.Event
) -> threading.Thread | None:
    if status_port <= 0:
        return None
    url = f"http://{host}:{status_port}/status"

    def _poll() -> None:
        while not stop_flag.is_set():
            try:
                with urllib.request.urlopen(url, timeout=1.5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                        state.bridge_status = data
                        state.bridge_status_ts = time.monotonic()
            except Exception:
                pass
            stop_flag.wait(2.0)

    t = threading.Thread(target=_poll, name="bridge-status-poller", daemon=True)
    t.start()
    return t


def run_viewer(args: argparse.Namespace) -> int:
    style = "emoji" if args.emoji else ("ascii" if args.ascii else ("classic" if args.no_emoji else None))
    state = LayoutState(args.host, args.port, args.control, style=style)
    status_stop = threading.Event()
    _start_status_poller(state, args.host, args.status_port, status_stop)
    sock: socket.socket | None = None
    rx_buf = b""
    next_connect_at = 0.0
    pending_roster_at = 0.0
    last_upstream_up: bool | None = None
    pending_coil_offs: list[tuple[float, int, int]] = []  # (due_ts, uid, pos)

    with TerminalIO() as term:
        last_draw = 0.0
        dirty = True
        try:
            while True:
                now = time.monotonic()

                # 1. Maintain TCP connection to bridge.py
                if sock is None and now >= next_connect_at:
                    try:
                        s = socket.create_connection((args.host, args.port), timeout=2.0)
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        s.setblocking(False)
                        sock = s
                        rx_buf = b""
                        state.connected = True
                        state.connected_at = now
                        state.local_addr = str(s.getsockname())
                        state.conn_error = ""
                        state.add_event("LINK", f"Connected to {args.host}:{args.port}", level="ok")
                        # Send initial read-only Ping + Track Power query and schedule lokliste pull
                        send_frame(sock, state, make_ping(hash_val=VIEWER_HASH))
                        send_frame(sock, state, _make_system_query(hash_val=VIEWER_HASH))
                        pending_roster_at = now + 0.35
                        dirty = True
                    except OSError as exc:
                        state.connected = False
                        state.conn_error = f"Connect failed: {exc}"
                        next_connect_at = now + 2.0
                        dirty = True

                # Track upstream 60117 transitions from /status (clear stale state & auto-refresh)
                up_now = state.upstream_up(now)
                if up_now is not None and up_now != last_upstream_up:
                    prev_up = last_upstream_up
                    last_upstream_up = up_now
                    if not up_now:
                        state.track_power = "UNKNOWN"
                        if prev_up is True:
                            state.add_event("LINK", "60117 upstream is DOWN", level="warn")
                        dirty = True
                    elif prev_up is False and sock is not None and state.connected:
                        state.add_event("LINK", "60117 upstream is UP - refreshing bus", level="ok")
                        send_frame(sock, state, make_ping(hash_val=VIEWER_HASH))
                        send_frame(sock, state, _make_system_query(hash_val=VIEWER_HASH))
                        if not state.locos:
                            pending_roster_at = now + 0.35
                        dirty = True

                # Delayed roster request after initial Ping
                if sock is not None and pending_roster_at > 0 and now >= pending_roster_at:
                    pending_roster_at = 0.0
                    send_frame(sock, state, _make_lokliste_request(hash_val=VIEWER_HASH))
                    dirty = True

                # Release energized DCC turnout coils after 200ms pulse
                if pending_coil_offs and sock is not None:
                    still_pending: list[tuple[float, int, int]] = []
                    for due, uid, pos in pending_coil_offs:
                        if now >= due:
                            send_frame(sock, state, make_accessory_cmd(uid, pos, 0))
                        else:
                            still_pending.append((due, uid, pos))
                    pending_coil_offs = still_pending

                # 2. Poll incoming CAN frames (short timeout keeps UI snappy)
                if sock is not None:
                    try:
                        readable, _, _ = select.select([sock], [], [], 0.05)
                    except (OSError, ValueError):
                        readable = []
                    if readable:
                        try:
                            chunk = sock.recv(4096)
                            if not chunk:
                                raise ConnectionResetError("Bridge closed connection")
                            rx_buf += chunk
                            frames, rx_buf = iter_frames(rx_buf)
                            for f in frames:
                                state.handle_frame(f, time.monotonic())
                            if frames:
                                dirty = True
                        except OSError as exc:
                            state.add_event("LINK", f"Disconnected: {exc}", level="bad")
                            state.conn_error = str(exc)
                            state.connected = False
                            state.track_power = "UNKNOWN"
                            try:
                                sock.close()
                            except OSError:
                                pass
                            sock = None
                            next_connect_at = time.monotonic() + 2.0
                            dirty = True
                else:
                    time.sleep(0.05)

                # 3. Poll keyboard commands
                while True:
                    key = term.poll_key()
                    if key is None:
                        break
                    if key in ("q", "Q", "\x03"):  # q or Ctrl+C
                        return 0
                    elif key in ("p", "P"):
                        if send_frame(sock, state, make_ping(hash_val=VIEWER_HASH)):
                            state.set_banner("Sent CAN Ping (0x18)")
                    elif key in ("r", "R"):
                        if send_frame(sock, state, _make_lokliste_request(hash_val=VIEWER_HASH)):
                            state.set_banner("Requested MS2 lokliste (0x20)")
                    elif key in ("f", "F"):
                        state.clean_feed = not state.clean_feed
                        state.set_banner(
                            "Clean view (pings/probes/polls hidden)"
                            if state.clean_feed
                            else "All frames (verbose)"
                        )
                    elif key in ("c", "C"):
                        state.events.clear()
                        state.set_banner("Cleared event log")
                    elif state.control_enabled and key == " ":
                        if send_frame(sock, state, make_system_cmd(0x00)):
                            state.track_power = "STOP"
                            state.set_banner("Sent SYSTEM STOP!")
                    elif state.control_enabled and key in ("g", "G"):
                        if send_frame(sock, state, make_system_cmd(0x01)):
                            state.track_power = "GO"
                            state.set_banner("Sent SYSTEM GO!")
                    elif state.control_enabled and key in ("1", "2", "3", "4", "5"):
                        idx = int(key) - 1
                        uid = DCC_TURNOUT_BASE + idx
                        t = state.turnouts[uid]
                        next_pos = 0 if t.position == 1 else 1
                        if send_frame(sock, state, make_accessory_cmd(uid, next_pos, 1)):
                            t.position = next_pos
                            t.energized = True
                            t.last_seen = time.monotonic()
                            pending_coil_offs.append((time.monotonic() + 0.2, uid, next_pos))
                            label = "STRAIGHT" if next_pos == 1 else "DIVERGE"
                            state.set_banner(f"Threw DCC Turnout #{idx + 1} -> {label}")
                    dirty = True

                # 4. Redraw at up to ~12 fps when active, or 2 fps for uptime/ages
                now = time.monotonic()
                if (dirty and (now - last_draw) >= 0.08) or (now - last_draw) >= 0.5:
                    sys.stdout.write(render_dashboard(state, now))
                    sys.stdout.flush()
                    last_draw = now
                    dirty = False
        except KeyboardInterrupt:
            return 0
        finally:
            status_stop.set()
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Live ANSI/VT100 terminal dashboard for the Märklin 60117 TCP CAN Bridge."
    )
    parser.add_argument(
        "--host",
        default="192.168.1.160",
        help="Bridge IP address (default: 192.168.1.160)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=15731,
        help="Bridge TCP port (default: 15731)",
    )
    parser.add_argument(
        "--status-port",
        type=int,
        default=15732,
        help="Bridge HTTP JSON /status port for 2-leg Pi health (default: 15732, 0 to disable)",
    )
    parser.add_argument(
        "--control",
        action="store_true",
        help="Enable live control hotkeys (g=GO, Space=STOP, 1-5=DCC turnouts)",
    )
    emoji_group = parser.add_mutually_exclusive_group()
    emoji_group.add_argument(
        "--emoji",
        action="store_true",
        help="Force rounded boxes + color emojis (for Windows Terminal / IDE / Linux)",
    )
    emoji_group.add_argument(
        "--no-emoji",
        action="store_true",
        help="Force classic CP437 box-drawing glyphs (safe in classic Windows CMD/PowerShell)",
    )
    emoji_group.add_argument(
        "--ascii",
        action="store_true",
        help="Force pure 7-bit ASCII borders and symbols",
    )
    args = parser.parse_args()
    return run_viewer(args)


if __name__ == "__main__":
    sys.exit(main())
