# AmbientCore

> Always-on Windows 11 tray widget that unifies live BLE environment sensors with full PC hardware monitoring — dark mode, voice alarms, zero cloud.

Built with Python · Bluetooth Low Energy · No cloud · No subscription · No data leaves your machine.

---

## What It Does

AmbientCore sits quietly in your Windows system tray and gives you two things at a glance:

- **Your environment** — live temperature and humidity from a Bluetooth sensor (tested with Xiaomi LYWSD03MMC, adaptable to any BLE sensor)
- **Your hardware** — CPU, GPU, RAM, disk and uptime from this PC, and the same from any Linux machines you point it at

Click the tray icon to open the full dark-mode dashboard. Close the dashboard and it keeps running in the background. AmbientCore can start automatically with Windows and requires no terminal once installed.

---

## What It Looks Like

```
┌─────────────────────────────────────┐
│   SYSTEM & CLIMATE MONITOR          │
├─────────────────────────────────────┤
│ ELECTRICAL CONNECTIONS              │
│   Temperature   26.4°C              │
│   Humidity      48%                 │
│   Battery       3107 mV (~100%)     │
├─────────────────────────────────────┤
│ CPU             Usage  14%          │
├─────────────────────────────────────┤
│ GPU (NVIDIA)                        │
│   Temperature   61°C                │
│   Usage         23%                 │
├─────────────────────────────────────┤
│ MEMORY (RAM)    Usage  42%          │
│ DISK (C:\)      Usage  68%          │
└───── Fleet ── Graph ── ⚙ Settings ──┘
```

CPU, RAM and disk temperatures and fan speeds are not shown on Windows — see [why](#why-there-is-no-cpu-temperature-on-windows). The Linux servers do report CPU temperature.

The **Fleet** window shows one bucket per machine:

```
┌──────────────────┬──────────────────┬──────────────────┐
│ workstation      │ local-srv-air    │ local-srv-desk   │
│ live · 17:10:21  │ live · 17:10:21  │ offline · 2d     │
│ CPU      2.7%    │ CPU      1.8%    │ CPU      0.5%    │
│ CPU temp  ---    │ CPU temp 51.0°C  │ CPU temp 30.0°C  │
│ Memory  35.2%    │ Memory  48.2%    │ Memory   5.8%    │
│ Disk    29.1%    │ Disk    21.1%    │ Disk     1.8%    │
│ Uptime  3d 3h    │ Uptime  1d 5h    │ Uptime  6d 9h    │
│ Room    26.5°C   │ Room      ---    │ Room      ---    │
│ GPU temp 34.0°C  │ GPU temp  ---    │ GPU temp  ---    │
└──────────────────┴──────────────────┴──────────────────┘
```

The **system tray icon** near the Windows clock shows room temperature on top and humidity below — drawn live onto the icon itself, no need to open the dashboard for a quick check.

---

## Features

- **Live BLE sensor** — reads directly from your Bluetooth sensor over BLE, no vendor app needed
- **Full PC stats** — CPU usage, GPU temperature & usage (NVIDIA), RAM usage, disk usage, uptime
- **Fleet dashboard** — one bucket per machine for this PC and the Linux servers, showing whether each is live and how long ago it was last heard from
- **Custom app icon** — thermometer + humidity droplet icon at 7 sizes (16–256 px), shown in the taskbar, title bar, and desktop shortcut
- **System tray icon** — always-on, live values drawn directly onto the icon graphic
- **Two-tier alarm system** — configurable warning (yellow) and critical (red) thresholds per sensor
- **Repeating voice + beep alarm** — on critical room temperature: three beep tones → spoken alert via Windows built-in speech → three beep tones → 8-second pause → repeats until temperature drops
- **SQLite logging** — all readings recorded every 30 seconds to a single database outside the app folder, kept in full for 7 days then averaged into 5-minute buckets
- **Cross-machine collection** — Linux servers run an agent that records locally and keeps its own history; this PC collects over Tailscale SSH and backfills anything missed while it was off
- **24-hour graph** — one line per machine for the chosen metric: CPU temperature, CPU usage, memory, disk, room temperature or GPU temperature
- **Telegram alerts** — a daily snapshot of every machine, plus warnings for sensor battery, sensor dropout, critical room temperature, and machines going quiet
- **Light theme** — switch between dark and light colour schemes from Settings; takes effect instantly without restarting
- **Persistent settings** — thresholds and theme saved to `%LOCALAPPDATA%\AmbientCore\config.json`, outside the folder rebuilds delete
- **Auto-reconnect** — recovers automatically if Bluetooth drops, retries every 10 seconds
- **Fails loudly** — write failures, notifier faults and unhandled UI errors go to `error.log`; `status.py` reports what is actually happening
- **Windows startup** — optional auto-start with Windows via registry (no admin rights needed)
- **Standalone EXE** — can be compiled to a self-contained executable with no Python requirement
- **Single instance** — a named mutex stops the startup entry and desktop shortcut both launching a copy

---

## Hardware Requirements

### Tested Sensor — Xiaomi LYWSD03MMC

| Property | Value |
|---|---|
| **Model** | Xiaomi Smart Temperature and Humidity Monitor |
| **Broadcast name** | `LYWSD03MMC` |
| **Protocol** | Bluetooth Low Energy (BLE 4.2) |
| **Data UUID** | `ebe0ccc1-7a0a-4b0c-8a1a-6ff2997da3a6` |
| **Data format** | 5 bytes — Temp (2B little-endian ÷100), Humidity (1B), Battery mV (2B little-endian) |
| **Battery** | CR2032 coin cell |

### PC Requirements

- Windows 10 / 11 with Bluetooth 4.0+ adapter
- NVIDIA GPU for GPU stats via `nvidia-smi` (AMD/Intel show N/A)
- Tailscale, if you want the fleet dashboard to collect from other machines

---

## Installation

### Option A — Python (recommended for development)

**1. Clone**
```powershell
git clone https://github.com/PBK-25/AmbientCore.git
cd AmbientCore
```

**2. Install dependencies**
```powershell
pip install bleak pystray pillow psutil matplotlib
```

| Package | Purpose |
|---|---|
| `bleak` | Bluetooth Low Energy |
| `pystray` | System tray icon |
| `pillow` | Drawing live values onto the tray icon + icon generation |
| `psutil` | CPU, RAM, disk stats |
| `matplotlib` | 24-hour temperature graph |

Everything else (`tkinter`, `winsound`, `subprocess`, `asyncio`, `sqlite3`, `urllib`) is Python standard library. The Linux agent needs no packages at all.

**3. Find your sensor's MAC address**
```powershell
python scanner.py
```
Look for your device in the list and note its **Address** (e.g. `A4:C1:38:87:3F:10`).

**4. Set your sensor address**

Open `widget.py` and update the constant near the top:
```python
TARGET_ADDRESS = "A4:C1:38:87:3F:10"   # ← your sensor's address
```

**5. Run the one-time setup** (generates icon, adds to startup, creates desktop shortcut)
```powershell
python install.py
```

**6. Run**
```powershell
python widget.py
```

> From now on use the Desktop shortcut or let Windows start it automatically on boot.

---

### Option B — Standalone EXE (no Python required to run)

**1. Build the exe** (only needs to be done once, requires Python + PyInstaller)
```powershell
pip install pyinstaller
python build_exe.py
```

Output: `dist\AmbientCore\AmbientCore.exe`

**2. Run the exe**

Double-click `AmbientCore.exe`. On first launch, a dialog asks if you want to add it to Windows startup and create a desktop shortcut — click **Yes** and it sets itself up automatically.

> You can share the entire `dist\AmbientCore\` folder with anyone on Windows — no Python installation needed.

---

## Why there is no CPU temperature on Windows

CPU, RAM and disk temperatures and fan speeds are not exposed by Windows through any ordinary API. Reading them requires a kernel driver with ring-0 access, and on this hardware neither available route is suitable:

- **LibreHardwareMonitor** reads them through WinRing0, which is the class of driver Microsoft's vulnerable-driver blocklist exists to stop. Using it would mean disabling Memory Integrity — a permanent reduction in kernel security, which is a poor trade for a temperature reading.
- **AMD's Ryzen Master SDK** ships a driver signed by AMD that coexists with Memory Integrity, but the released SDK (2.14.2, November 2024) predates the Ryzen 9 9950X3D and fails with `Platform init failed`.

What is shown instead needs no driver at all: CPU usage, memory, disk, uptime, and GPU temperature via `nvidia-smi`.

The Linux agents are unaffected — they read CPU temperature from `/sys/class/thermal`, which needs neither a driver nor root.

---

## Alarm Settings

Click **⚙ Settings** in the dashboard to configure:

| Threshold | Default | Effect |
|---|---|---|
| Room Temp — Warning | 40 °C | Value turns **yellow** |
| Room Temp — Critical | 50 °C | Value turns **red** + repeating voice alarm |
| GPU Temp — Warning | 80 °C | Value turns **yellow** |
| CPU Usage — Warning | 90 % | Value turns **yellow** |
| RAM Usage — Warning | 85 % | Value turns **yellow** |

**Alarm pattern (repeats until temp drops):**
```
Beep Beep Beep  →  "Room temperature critical. Please shut down power now."  →  Beep Beep Beep  →  8s pause  →  ...
```

Voice uses Windows' built-in speech synthesis — no extra packages or internet required.

> **Why 40 / 50 °C?** These defaults are designed for monitoring ambient air inside a confined cable management space. 40 °C signals poor airflow; 50 °C means power bricks and capacitors are under thermal stress and the setup should be investigated immediately.

---

## Fleet — Collecting From Other Machines

Each Linux machine runs `agent.py` as a user service and records to **its own**
database. That machine is the authority on its own history, and it keeps
recording whether or not this PC is on.

This PC collects over Tailscale SSH every 60 seconds, asking each machine for
everything since the last successful round. Nothing is exposed to the network
by the server, and no inbound firewall rule is needed here.

Two properties make it safe to run at any time:

- **Idempotent.** Rows upsert on `(machine, timestamp)`, so collecting the same window twice can neither duplicate nor blank a reading.
- **Resumable.** The watermark only advances after rows are stored, so an interrupted round is retried rather than skipped.

Together those mean a machine that was unreachable for days backfills in full
on the next successful round. That has been exercised in practice: after this
PC was off for two days, one round recovered 4,559 rows, and a server being
powered down did not block collection from the other.

In the Fleet window a machine reads **live** for two minutes after its newest
reading, then shows how long ago it was last heard from. Past fifteen minutes
its values are dimmed, so figures from a machine that has gone quiet are never
mistaken for current ones.

Machines are listed in `REMOTES` at the top of `sync.py`, by Tailscale IP.
Setup for a new server is in [`agent_install.md`](agent_install.md).

---

## Telegram Alerts

AmbientCore can send a daily snapshot of every machine and warn you the moment something needs attention.

**Setup.** Create `%LOCALAPPDATA%\AmbientCore\telegram.env` with both credentials:

```
TELEGRAM_BOT_TOKEN=<your token>
TELEGRAM_CHAT_ID=<your chat id>
```

Both are kept out of `config.json` on purpose: so settings can be shared or inspected without leaking the token, and so setup is a single file to create rather than a file plus a config edit that can be left half-done. The remaining settings live in `%LOCALAPPDATA%\AmbientCore\config.json`, which the app writes on first run:

| Setting | Default | Meaning |
|---|---|---|
| `telegram_enabled` | `true` | Master switch |
| `telegram_chat_id` | — | Where messages go |
| `daily_report_hour` | `8` | Hour of the day for the snapshot |
| `batt_warn_mv` | `2800` | Room sensor battery warning |
| `batt_critical_mv` | `2500` | Room sensor battery critical |
| `sensor_offline_minutes` | `15` | Silence before the sensor counts as offline |
| `machine_offline_minutes` | `30` | Silence before a machine counts as offline |

**What it sends.** A daily snapshot of all machines, plus a warning when any of these begin, and a matching message when each one clears:

- Room sensor battery low, then critical
- Room sensor stopped reporting — which is what a flat battery looks like
- Room temperature at or above the critical threshold
- Any machine going quiet

**Why those battery numbers.** They are taken from watching the first cell die rather than from a datasheet. It held near 2850 mV for three weeks, began falling at 2800 mV, and was flat eleven days later; 2500 mV left about four days. So the warning gives a week or two of notice and the critical level means replace it now.

Alerts are edge-triggered and their state is kept in the database, so a condition notifies once when it starts rather than every minute, and restarting the app does not resend a warning already delivered. The battery check uses the median over the last half hour, because the cell sags while the sensor transmits and a single sample swings by hundreds of millivolts.

---

## Adding a Different BLE Sensor

AmbientCore works with any BLE sensor that sends data via notifications. Here is how to adapt it.

### Step 1 — Discover the device

```powershell
python scanner.py
```

Update `widget.py`:
```python
TARGET_ADDRESS = "XX:XX:XX:XX:XX:XX"
```

### Step 2 — Find the data UUID

**Option A — Mobile app**
Use **nRF Connect** (Android/iOS) or **BLE Scanner**. Connect to your sensor and look for a characteristic with an **N** (Notify) flag. That UUID is what you need.

**Option B — Python script**
```python
import asyncio
from bleak import BleakClient

TARGET = "XX:XX:XX:XX:XX:XX"

async def main():
    async with BleakClient(TARGET) as c:
        for service in c.services:
            print(f"\nService: {service.uuid}")
            for char in service.characteristics:
                print(f"  Char: {char.uuid}  Props: {char.properties}")

asyncio.run(main())
```

Update `widget.py`:
```python
DATA_UUID = "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"
```

### Step 3 — Decode the bytes

Temporarily replace `_ble_notify` in `widget.py` to print raw bytes:
```python
def _ble_notify(sender, raw):
    print(f"Raw ({len(raw)} bytes): {list(raw)}  hex: {raw.hex()}")
```

Once you know the byte layout, update the decoder:
```python
# Example — 2-byte big-endian temperature ÷ 10, 1-byte humidity
def _ble_notify(sender, raw):
    sensors["room_temp"] = int.from_bytes(raw[0:2], "big") / 10.0
    sensors["room_hum"]  = raw[2]
    sensors["room_batt"] = None
```

### Common sensor byte formats

| Sensor | Byte layout | Decode |
|---|---|---|
| **Xiaomi LYWSD03MMC** | `[T_lo, T_hi, H, B_lo, B_hi]` | `int.from_bytes(data[0:2], 'little') / 100.0` |
| **Xiaomi LYWSD03MMC (ATC firmware)** | UUID `00002a6e-…` | `int.from_bytes(data[0:2], 'big') / 100.0` |
| **Govee H5075 / H5074** | Advertisement data | Passive scan only — no notify UUID |
| **Inkbird IBS-TH2** | UUID `0000fff4-…` | Requires pairing first |
| **SHT31 / generic SHT sensor** | `[T_hi, T_lo, H_hi, H_lo]` | `int.from_bytes(data[0:2], 'big') * 175 / 65535 - 45` |

### Step 4 — Rename the section label (optional)

```python
s = _make_section(content, "SERVER ROOM", BLUE)   # rename from "ELECTRICAL CONNECTIONS"
```

---

## File Structure

```
AmbientCore/
├── widget.py           # Main app — run this
├── storage.py          # SQLite schema, retention, import; shared with the agent
├── sync.py             # Collects readings from the other machines over SSH
├── notify.py           # Telegram snapshot and alerts
├── agent.py            # Linux agent — records locally, no dependencies
├── status.py           # Prints what is actually happening
├── install.py          # One-time setup: icon + startup + desktop shortcut
├── build_exe.py        # Builds a standalone AmbientCore.exe via PyInstaller
├── scanner.py          # BLE device discovery utility
├── icon.ico            # App icon (7 sizes: 16–256 px)
├── agent_install.md    # Setting the agent up on a Linux server
└── README.md
```

Everything the app generates lives in `%LOCALAPPDATA%\AmbientCore\`, deliberately outside the repo and outside `dist\`:

```
%LOCALAPPDATA%\AmbientCore\
├── ambientcore.db      # All readings, all machines
├── config.json         # Settings, written on first run
├── telegram.env        # Bot token and chat id — never committed
├── error.log           # Failures that would otherwise be silent
├── .setup_done         # First-run marker
└── logs\               # Imported CSV history from before SQLite
```

> `config.json`, `telegram.env`, `dist/` and CSV logs are excluded via `.gitignore` — they are generated locally, and two of them contain personal data.
>
> **Why outside `dist\`?** `build_exe.py` deletes that folder on every build. Anything kept there — logs, settings, the first-run marker — silently disappears on the next rebuild. All three were caught doing exactly that.

---

## Removing from Startup

```powershell
python install.py --uninstall
```

---

## Data Logging

AmbientCore records every sensor reading to a SQLite database every 30 seconds:

```
%LOCALAPPDATA%\AmbientCore\ambientcore.db
```

Metrics: `room_temp, room_hum, room_batt_mv, cpu_usage, cpu_temp, gpu_temp, gpu_usage, ram_usage, disk_usage, uptime_s`

The schema is generated from that list, so the table and the metrics cannot drift apart, and `init()` adds any column introduced later without a rebuild.

The data lives outside the app folder, so rebuilding the exe cannot delete recorded history. Click **Open Log Folder** in the graph window to open that location in Explorer.

Rows are keyed on machine name plus timestamp, and writes are upserts. Storing the same reading twice can neither duplicate nor lose it — which is what lets other machines' history merge in safely.

**Retention.** Readings are kept in full for 7 days, then averaged into 5-minute buckets. Without this the file would grow forever; with it, it settles at a few megabytes.

**Migration.** Older daily CSV files in `%LOCALAPPDATA%\AmbientCore\logs\` are imported automatically on first run and left untouched. The import is safe to repeat.

Readings are recorded even when the BLE sensor is offline — the room values are left blank and PC stats keep recording.

---

## 24-Hour Graph

Click **Graph** in the dashboard bottom bar (or **24h Graph** in the tray menu) for the last 24 hours, with one line per machine.

Pick the metric from **Show:** at the bottom — CPU temperature, CPU usage, memory, disk, room temperature, or GPU temperature. Machines without that sensor are absent rather than drawn flat at zero, so CPU temperature shows the servers and GPU temperature shows only this PC.

- Line colours match the fleet bucket accents, so a machine looks the same in both windows
- Dashed threshold lines appear where an alarm setting applies to the metric on screen
- Auto-refreshes every 60 seconds and follows the active dark/light theme

---

## Light Theme

Open **⚙ Settings** and choose **Dark** or **Light** under the Theme section. The dashboard rebuilds instantly — no restart required.

---

## Roadmap

Done since the first release:

- [x] SQLite storage with retention, replacing daily CSV files
- [x] Cross-machine collection from Linux servers over Tailscale
- [x] Fleet dashboard, one bucket per machine
- [x] Multi-machine graph with a metric selector
- [x] Telegram daily snapshot and alerts

Still open:

- [ ] `local-srv-desk` has been powered off since 2026-08-17; it backfills automatically when it returns
- [ ] Settings window has no Telegram controls — chat id and thresholds are edited in `config.json`
- [ ] Multi-sensor support — monitor several rooms at once
- [ ] AMD GPU support via WMI
- [ ] Win+W Widget Board support (PWA / Microsoft Store)

---

## Contributing

Pull requests are welcome. For major changes please open an issue first.

```bash
git checkout -b feature/my-feature
git commit -m "Add my feature"
# open a pull request
```

---

## License

**AmbientCore Non-Commercial License**

Free to use, copy, modify, and share for **personal and non-commercial purposes**.
Commercial use of any kind requires prior written permission from the author.

See [`LICENSE`](LICENSE) for the full terms.

---

*Made by [PBK-25](https://github.com/PBK-25)*
