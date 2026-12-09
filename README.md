# Märklin 60117 Bridge

A clean, minimal, stdlib-only Python TCP bridge connecting devices on your home LAN (PCs, Rocrail/iTrain, and even a **60667 Mobile Station WLAN** on home Wi-Fi) to a Märklin 60117 WLAN-Box via a Raspberry Pi — complete with a live terminal dashboard (`mbviewer.py`).

## What We Proved (`probe.py` & Live Hardware)

- The Märklin 60117 (`192.168.160.1`) bridges real CAN bus traffic over **TCP port `15731`** (up to 4 simultaneous TCP clients).
- Over **UDP**, the 60117 only echoes frames back without reaching the Gleisbox CAN bus.
- `bridge.py` holds **one** persistent TCP connection upstream to the 60117 (using only 1 of its 4 slots) and multiplexes exact 13-byte CAN frames across unlimited LAN TCP clients — including **non-reflecting LAN peer fan-out** (each client's frames go to the 60117 and all *other* LAN clients, never back to the sender).
- Verified live on real hardware with a **60116 Gleisbox 2**, wired **60653 Mobile Station 2**, and **60667 Mobile Station WLAN** connected over home Wi-Fi directly to `<Pi LAN IP>:15731` (no mDNS or UDP discovery shim required).

---

## Files

- `can_frame.py` — 13-byte Märklin CAN frame builder & decoder (`0x0010` Gleisbox, `0x0033` MS2, `0x0035` MS WLAN, etc.)
- `can_state.py` — Shared pure-stdlib CAN layout state machine (devices, MS2 `lokliste` reassembly, locos, turnouts, telemetry, CAN command builders) used by both `mbviewer.py` and `webpanel.py`
- `bridge.py` — Minimal `asyncio` TCP-to-TCP CAN bridge with auto-reconnect, non-reflecting peer fan-out, optional size-capped rotating log file (`--log-file`), and lightweight HTTP JSON `/status` endpoint (`:15732`)
- `marklin-bridge.service` — Hardened high-priority (`Nice=-10`) `systemd` unit running non-privileged with RAM-only rotating logs (`/run/marklin-bridge/bridge.log`, zero SD card writes)
- `marklin-webpanel.service` — Optional companion `systemd` unit for `webpanel.py` with lower scheduling priority (`Nice=10`, `CPUQuota=50%`, `MemoryMax=128M`), RAM-only rotating logs (`/run/marklin-webpanel/webpanel.log`), and simple `--host` offloading
- `mbviewer.py` — Pure-stdlib ANSI/VT100 live terminal dashboard (2-leg Pi Bridge Health, track power, CAN devices, MS2 loco roster with speed bars & functions, DCC turnouts 1–5, Clean/All Frames feed, optional `--control` mode)
- `webpanel.py` + `webpanel.html` — Pure-stdlib interactive Web Dashboard & **reference/demo** *WinterWonderland* SVG Track Map (locos, track power, telemetry & live CAN feed work on any layout; the SVG schematic & `W1`–`W5` turnouts are a layout-specific template you can customize)
- `client.py` — Minimal PC/Pi TCP CAN test client (sends Ping or raw frames, prints live decoded frames)
- `probe.py` — Raspberry Pi network, routing, TCP `15731`, and UDP diagnostic tool

Zero external Python packages — pure Python standard library only.

---

## Quick Start

### 1. Run as `systemd` Services on the Raspberry Pi (Recommended)

Symlink the bridge unit straight from the repo so `git pull` keeps it in sync:

```bash
sudo systemctl disable --now marklin-bridge.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/marklin-bridge.service
sudo systemctl enable --now /opt/marklin-bridge/Marklin-60117/marklin-bridge.service
sudo systemctl status marklin-bridge.service
```

Optionally enable the companion web dashboard service on the same Pi (serves `http://<Pi-IP>:8080`):

```bash
sudo systemctl enable --now /opt/marklin-bridge/Marklin-60117/marklin-webpanel.service
sudo systemctl status marklin-webpanel.service
```

Logs for both services rotate strictly in RAM (`tmpfs`, capped at `1 MiB` × 2 files = `2 MiB` max each) with `ProtectSystem=strict` and `python3 -B` (zero SD card writes):

```bash
tail -f /run/marklin-bridge/bridge.log
tail -f /run/marklin-webpanel/webpanel.log
```

Bridge health JSON is served on port `15732` (open in a browser or `curl`):

```bash
curl http://192.168.1.160:15732/status
```

After pulling updates that touch either `.service` file, run:

```bash
sudo systemctl daemon-reload && sudo systemctl restart marklin-bridge.service marklin-webpanel.service
```

#### Protecting Real-Time CAN Timing & Offloading the Web Dashboard

- **Priority isolation:** `marklin-bridge.service` runs at elevated priority (`Nice=-10`, `IOSchedulingPriority=0`), while `marklin-webpanel.service` yields CPU and I/O (`Nice=10`, `IOSchedulingClass=idle`, `CPUQuota=50%`, `MemoryMax=128M`) so browser traffic never stalls CAN frames.
- **Offloading to another machine:** Because `webpanel.py` only talks to `bridge.py` over TCP (`15731` / `15732`), you can move it off the Pi anytime — stop `marklin-webpanel.service` on the Pi and run `webpanel.py --host 192.168.1.160` (or install `marklin-webpanel.service` with `--host 192.168.1.160`) on another Linux box, mini-PC, or workstation. `Wants=marklin-bridge.service` is a soft dependency and is safely ignored on remote hosts.
- **Prevent background OS update spikes (optional):** On a dedicated Raspberry Pi layout controller, unattended `apt` jobs can still cause CPU spikes and train overshoots. You can disable automatic timers and run `sudo apt update && sudo apt upgrade` manually between sessions:
  ```bash
  sudo systemctl disable --now apt-daily.timer apt-daily-upgrade.timer
  ```
- **Sudden power-off resilience (optional):** Enable **Overlay File System** in `sudo raspi-config` → `Performance Options` so the Pi tolerates sudden power-off right alongside your layout transformer. Because logs live in `/run` and `-B` skips `.pyc` writes, both services work out of the box on a read-only root.

### 2. Run Manually on the Pi (Foreground / Debugging)

```bash
python3 bridge.py --marklin-ip 192.168.160.1 --listen-host 0.0.0.0 --listen-port 15731
```

*(Optional flags: `--quiet`, `--log-file PATH`, `--log-max-bytes N`, `--status-port 15732` (`0` to disable), `--marklin-iface wlan0`, `--home-iface eth0`.)*

### 3. Interactive Web Dashboard & Demo Track Map (`webpanel.py`)

> **Note for users with a different layout:** The bridge, locomotive roster/throttle, track power, Gleisbox telemetry, and live CAN feed all work automatically on **any** Märklin layout. The **SVG track schematic** in `webpanel.html` and the 5 default DCC turnouts (`W1`–`W5` in `can_state.py`) are tailored to the author's *WinterWonderland* layout as a **working demo / starting template** — skip `webpanel.py` if you control your layout with Rocrail, iTrain, or an MS WLAN.
>
> **Why `Layout/layout.png` is in this repo:** That track-plan screenshot is the exact visual reference used to generate `webpanel.html`'s SVG schematic. Rather than building a full track-plan editor, the easiest way to adapt the web panel to your own railroad is to draw or screenshot your own track plan (labeling your turnout addresses) and hand it — together with `webpanel.html` and `can_state.py` (`DEFAULT_TURNOUTS`) — to Gemini or another AI to generate your custom schematic.

Run on your PC **or** directly on the Raspberry Pi (zero pip packages):

```powershell
python webpanel.py --host 192.168.1.160
```

Then open **`http://127.0.0.1:8080`** (or **`http://<host-ip>:8080`** from any phone, tablet, or PC on your home LAN).

- **Interactive SVG schematic** (demo layout: *WinterWonderland*, `Layout/layout.png`) — click `W1`–`W5` on the map (or press `1`–`5`) to throw DCC turnouts and highlight the active path:
  - `W1` Lower Left (Yard Entry) · `W2` Lower Left Inner (Yard Split) · `W3` Upper Left (Top Outside Siding) · `W4` Lower Right (Bottom Outside Siding) · `W5` Upper Right (Top Inner Siding)
- **Locomotive controller:** auto-synced MS2 roster with `◀`/`▶` arrows & pills, slider + `-5%`/`-1%`/`0`/`+1%`/`+5%` buttons, `REV`/`FWD`, and `F0`–`F15`
- **Safety:** starts in **View Only** until you click **Arm Control** (Emergency **STOP** / `Space` always stays one click away; pass `--read-only` to disable all write endpoints server-side)

### 4. Live Terminal Dashboard (`mbviewer.py`)

```powershell
python mbviewer.py --host 192.168.1.160
```

- **Hotkeys:** `p` Ping · `r` Refresh MS2 roster · `f` Toggle Clean View / All Frames · `c` Clear log · `q` Quit
- **Control mode:** add `--control` to unlock `g` (Track GO), `Space` (Track STOP), and `1`–`5` (toggle DCC turnouts 1–5)
- **Terminal styles:** auto-detects modern terminals (`--emoji` for Windows Terminal / IDE / Linux SSH), classic Windows CMD/PowerShell (`--no-emoji`, CP437-safe), or `--ascii`

### 5. Simple CLI Test & External Clients

```powershell
# Quick 5-second Ping test:
python client.py --host 192.168.1.160 --timeout 5

# Passive raw CAN stream:
python -u client.py --host 192.168.1.160 --no-ping
```

To connect a **60667 MS WLAN** over home Wi-Fi, or **Rocrail** (`mbus`) / **iTrain**, point it at `<Pi eth0 IP>:15731` (e.g. `192.168.1.160:15731`) over **TCP**.

---

## Diagnostic Probe

```bash
python3 probe.py --ip 192.168.160.1 --listen 8
```

---

## Tests

Zero-dependency `unittest` regression suite (real captured CAN frames, real loopback TCP sockets, CP437 & box-alignment checks):

```powershell
python -m unittest discover -s tests -v
```

