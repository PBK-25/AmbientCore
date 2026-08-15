import asyncio
import ctypes
import threading
import tkinter as tk
from tkinter import messagebox
from datetime import datetime, timedelta
import psutil
import pystray
import subprocess
import json
import os
import sys
import time
import socket
import winsound
from PIL import Image, ImageDraw, ImageFont
from bleak import BleakClient

import storage
import sync

# ── Constants ──────────────────────────────────────────────────────────────────
TARGET_ADDRESS = "A4:C1:38:87:3F:10"
DATA_UUID      = "ebe0ccc1-7a0a-4b0c-8a1a-6ff2997da3a6"

if getattr(sys, "frozen", False):
    _DIR    = os.path.dirname(sys.executable)
    _BUNDLE = sys._MEIPASS
else:
    _DIR    = os.path.dirname(os.path.abspath(__file__))
    _BUNDLE = _DIR

CONFIG_FILE = os.path.join(_DIR,    "config.json")
ICON_PATH   = os.path.join(_BUNDLE, "icon.ico")

# Data lives outside the app folder so rebuilding the exe (which wipes dist\)
# can never destroy recorded history.
DATA_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"),
    "AmbientCore",
)
LOG_DIR = os.path.join(DATA_DIR, "logs")        # imported CSV history
DB_PATH = os.path.join(DATA_DIR, "ambientcore.db")
os.makedirs(LOG_DIR, exist_ok=True)

# Identifies this machine's rows. Matches the Tailscale name so the dashboard
# buckets line up with the tailnet.
MACHINE_NAME = socket.gethostname().lower()

DEFAULT_CFG = {
    "room_warn":      40.0,
    "room_critical":  50.0,
    "gpu_warn":       80.0,
    "cpu_usage_warn": 90.0,
    "ram_warn":       85.0,
    "sound_alarm":    True,
    "theme":          "dark",
}

# ── Theme ──────────────────────────────────────────────────────────────────────
_DARK = {
    "BG":     "#1e1e1e",
    "PANEL":  "#252526",
    "BORDER": "#3c3c3c",
    "DIM":    "#6e6e6e",
    "WHITE":  "#d4d4d4",
    "BLUE":   "#4fc3f7",
    "GREEN":  "#a5d6a7",
    "ORANGE": "#ffb74d",
    "RED":    "#ef5350",
    "YELLOW": "#ffd54f",
}
_LIGHT = {
    "BG":     "#f5f5f5",
    "PANEL":  "#e8e8e8",
    "BORDER": "#bdbdbd",
    "DIM":    "#757575",
    "WHITE":  "#212121",
    "BLUE":   "#0288d1",
    "GREEN":  "#388e3c",
    "ORANGE": "#e64a19",
    "RED":    "#c62828",
    "YELLOW": "#f57f17",
}

BG = PANEL = BORDER = DIM = WHITE = BLUE = GREEN = ORANGE = RED = YELLOW = ""

def _load_theme():
    global BG, PANEL, BORDER, DIM, WHITE, BLUE, GREEN, ORANGE, RED, YELLOW
    t  = _DARK if cfg.get("theme", "dark") == "dark" else _LIGHT
    BG     = t["BG"]
    PANEL  = t["PANEL"]
    BORDER = t["BORDER"]
    DIM    = t["DIM"]
    WHITE  = t["WHITE"]
    BLUE   = t["BLUE"]
    GREEN  = t["GREEN"]
    ORANGE = t["ORANGE"]
    RED    = t["RED"]
    YELLOW = t["YELLOW"]

# ── Config ─────────────────────────────────────────────────────────────────────
def load_cfg():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f:
                stored = json.load(f)
            out = DEFAULT_CFG.copy()
            out.update(stored)
            return out
        except Exception:
            pass
    return DEFAULT_CFG.copy()

def save_cfg():
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)

cfg = load_cfg()
_load_theme()

# ── Shared sensor state ────────────────────────────────────────────────────────
sensors = {
    "room_temp":  None,
    "room_hum":   None,
    "room_batt":  None,
    "cpu_usage":  None,
    "cpu_temp":   None,
    "gpu_temp":   None,
    "gpu_usage":  None,
    "ram_usage":  None,
    "ram_temp":   None,
    "disk_usage": None,
    "disk_temp":  None,
    "uptime_s":   None,
    "fans":       {},
    "lhm_active": False,
}

_alarm_active = False
tray_obj      = None

# ── Logging ────────────────────────────────────────────────────────────────────
_24h_buffer = []   # list of (datetime, float) for room_temp
_24h_lock   = threading.Lock()

_error_counts = {}
_error_lock   = threading.Lock()


def _note_error(where, every=20):
    """Append the current exception to the error log, keeping one in `every`.

    Called from paths that must not raise. Writing every occurrence of a
    once-per-30s failure would be noise, so only the first and then each
    `every`-th are kept, with the running count.
    """
    import traceback
    with _error_lock:
        n = _error_counts.get(where, 0) + 1
        _error_counts[where] = n
        if n != 1 and n % every:
            return
    try:
        with open(os.path.join(DATA_DIR, "error.log"), "a") as f:
            f.write(f"\n--- {datetime.now():%Y-%m-%d %H:%M:%S} {where} "
                    f"(occurrence {n}) ---\n")
            traceback.print_exc(file=f)
    except Exception:
        pass


def _log_reading():
    # Log even when the BLE sensor is offline (dead battery, out of range).
    # Room columns are left blank; PC stats keep recording regardless.
    now = datetime.now()

    values = {
        "room_temp":    sensors["room_temp"],
        "room_hum":     sensors["room_hum"],
        "room_batt_mv": sensors["room_batt"],
        "cpu_usage":    sensors["cpu_usage"],
        "cpu_temp":     sensors["cpu_temp"],
        "gpu_temp":     sensors["gpu_temp"],
        "gpu_usage":    sensors["gpu_usage"],
        "ram_usage":    sensors["ram_usage"],
        "disk_usage":   sensors["disk_usage"],
        "uptime_s":     sensors["uptime_s"],
    }
    try:
        storage.record(DB_PATH, MACHINE_NAME, now.timestamp(), values)
    except Exception:
        # Never silently: a failing write leaves the app looking healthy while
        # recording nothing, which is exactly the failure that is hardest to
        # notice. Rate-limited so a persistent fault cannot fill the disk.
        _note_error("record")

    cutoff = now - timedelta(hours=24)
    with _24h_lock:
        # Only real readings go in the graph buffer — a blank room temp is a
        # gap in the line, not a data point.
        if sensors["room_temp"] is not None:
            _24h_buffer.append((now, sensors["room_temp"]))
        while _24h_buffer and _24h_buffer[0][0] < cutoff:
            _24h_buffer.pop(0)


def _load_room_history():
    """Last 24h of room temperature for this machine, as (datetime, float)."""
    try:
        return storage.history(DB_PATH, "room_temp", hours=24, machine=MACHINE_NAME)
    except Exception:
        return []


# ── BLE thread ─────────────────────────────────────────────────────────────────
def _ble_notify(sender, raw):
    sensors["room_temp"] = int.from_bytes(raw[0:2], "little") / 100.0
    sensors["room_hum"]  = raw[2]
    if len(raw) >= 5:
        sensors["room_batt"] = int.from_bytes(raw[3:5], "little")

async def _ble_loop():
    while True:
        try:
            async with BleakClient(TARGET_ADDRESS) as c:
                await c.start_notify(DATA_UUID, _ble_notify)
                while True:
                    await asyncio.sleep(1)
        except Exception:
            sensors["room_temp"] = None
            await asyncio.sleep(10)

def run_ble():
    asyncio.run(_ble_loop())

# ── LibreHardwareMonitor WMI query ─────────────────────────────────────────────
_LHM_PS = (
    "try {"
    "  $s = Get-WmiObject -Namespace root\\LibreHardwareMonitor -Class Sensor -EA Stop;"
    "  $s | Select-Object Name,Value,SensorType | ConvertTo-Json -Compress"
    "} catch { '' }"
)

def _query_lhm():
    try:
        r = subprocess.run(
            ["powershell", "-NonInteractive", "-Command", _LHM_PS],
            capture_output=True, text=True, timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        txt = r.stdout.strip()
        if not txt:
            return None
        raw = json.loads(txt)
        return [raw] if isinstance(raw, dict) else raw
    except Exception:
        return None

def _parse_lhm(items):
    out = {"fans": {}}
    cpu_core_temps = []

    for item in items:
        name  = (item.get("Name") or "").strip()
        stype = (item.get("SensorType") or "").strip()
        val   = item.get("Value")
        if val is None:
            continue
        nl = name.lower()

        if stype == "Temperature":
            if "cpu package" in nl:
                out["cpu_temp"] = round(float(val), 1)
            elif "cpu" in nl and "core" in nl:
                cpu_core_temps.append(float(val))
            if "gpu core" in nl:
                out["gpu_temp"] = round(float(val), 1)
            if any(x in nl for x in ("ssd", "hdd", "nvme", "drive", "disk", "storage")):
                out.setdefault("disk_temp", round(float(val), 1))
            if any(x in nl for x in ("memory", "dram", "dimm")):
                out.setdefault("ram_temp", round(float(val), 1))

        elif stype == "Fan":
            rpm = int(float(val))
            if rpm > 0:
                out["fans"][name] = rpm

    if "cpu_temp" not in out and cpu_core_temps:
        out["cpu_temp"] = round(max(cpu_core_temps), 1)

    return out

# ── Stats thread ───────────────────────────────────────────────────────────────
def run_stats():
    lhm_countdown = 0

    while True:
        sensors["cpu_usage"] = psutil.cpu_percent(interval=1)
        sensors["ram_usage"] = psutil.virtual_memory().percent
        try:
            sensors["disk_usage"] = psutil.disk_usage("C:\\").percent
        except Exception:
            sensors["disk_usage"] = None

        # Uptime, so this PC's fleet bucket reads the same as the servers'.
        try:
            sensors["uptime_s"] = time.time() - psutil.boot_time()
        except Exception:
            sensors["uptime_s"] = None

        try:
            r = subprocess.run(
                ["nvidia-smi",
                 "--query-gpu=temperature.gpu,utilization.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.strip():
                parts = r.stdout.strip().split(",")
                sensors["gpu_temp"]  = float(parts[0].strip())
                sensors["gpu_usage"] = float(parts[1].strip())
            else:
                sensors["gpu_temp"] = sensors["gpu_usage"] = None
        except Exception:
            sensors["gpu_temp"] = sensors["gpu_usage"] = None

        lhm_countdown -= 1
        if lhm_countdown <= 0:
            lhm_data = _query_lhm()
            if lhm_data:
                parsed = _parse_lhm(lhm_data)
                for key in ("cpu_temp", "disk_temp", "ram_temp", "fans"):
                    if key in parsed:
                        sensors[key] = parsed[key]
                if sensors["gpu_temp"] is None and "gpu_temp" in parsed:
                    sensors["gpu_temp"] = parsed["gpu_temp"]
                sensors["lhm_active"] = True
                lhm_countdown = 3
            else:
                sensors["cpu_temp"]   = None
                sensors["disk_temp"]  = None
                sensors["ram_temp"]   = None
                sensors["fans"]       = {}
                sensors["lhm_active"] = False
                lhm_countdown = 10

# ── Remote collection thread ───────────────────────────────────────────────────
SYNC_INTERVAL = 60

# Last outcome per machine, for the dashboard to show. Written only here.
sync_status = {}
_sync_lock  = threading.Lock()


def run_sync():
    """Collect from the other machines on a timer.

    Each round asks every server for whatever it recorded since last time, so
    a machine that was unreachable simply catches up on the next successful
    round. Failures are kept per machine — one server being down must not
    stop the others being collected.
    """
    while True:
        try:
            results = sync.collect_all(DB_PATH)
            with _sync_lock:
                for machine, (stored, err) in results.items():
                    sync_status[machine] = {
                        "at":     datetime.now(),
                        "stored": stored,
                        "error":  err,
                    }
        except Exception:
            _note_error("sync")
        time.sleep(SYNC_INTERVAL)


# ── Alarm ──────────────────────────────────────────────────────────────────────
def _tts(text):
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$s.Speak('{text}')"
    )
    try:
        subprocess.run(
            ["powershell", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except Exception:
        pass

def _alarm_worker():
    global _alarm_active
    while _alarm_active:
        for _ in range(3):
            if not _alarm_active:
                return
            try:
                winsound.Beep(1000, 350)
            except Exception:
                pass
            time.sleep(0.12)

        if not _alarm_active:
            return

        _tts("Room temperature critical. Please shut down power now.")

        if not _alarm_active:
            return

        for _ in range(3):
            if not _alarm_active:
                return
            try:
                winsound.Beep(1000, 350)
            except Exception:
                pass
            time.sleep(0.12)

        for _ in range(80):
            if not _alarm_active:
                return
            time.sleep(0.1)

def _trigger_alarm():
    global _alarm_active
    if not _alarm_active:
        _alarm_active = True
        threading.Thread(target=_alarm_worker, daemon=True).start()

def _clear_alarm():
    global _alarm_active
    _alarm_active = False

# ── Tray icon ──────────────────────────────────────────────────────────────────
def _tray_image():
    img  = Image.new("RGBA", (64, 64), (30, 30, 30, 255))
    draw = ImageDraw.Draw(img)
    try:
        fnt_big = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 22)
        fnt_sm  = ImageFont.truetype("C:/Windows/Fonts/arial.ttf",   16)
    except Exception:
        fnt_big = fnt_sm = ImageFont.load_default()

    t = sensors["room_temp"]
    h = sensors["room_hum"]
    draw.text((32, 17), f"{t:.0f}°" if t is not None else "---",
              fill=(79, 195, 247), font=fnt_big, anchor="mm")
    draw.text((32, 47), f"{h}%" if h is not None else "--",
              fill=(165, 214, 167), font=fnt_sm, anchor="mm")
    return img

def _refresh_tray():
    if tray_obj is None:
        return
    tray_obj.icon = _tray_image()
    t = sensors["room_temp"]
    h = sensors["room_hum"]
    tray_obj.title = (
        f"{t:.1f}°C  ·  {h}%"
        if t is not None and h is not None
        else "Connecting…"
    )

def run_tray():
    global tray_obj
    menu = pystray.Menu(
        pystray.MenuItem(
            "Open Dashboard",
            lambda i, it: root.after(0, _show_dashboard),
            default=True,
        ),
        pystray.MenuItem(
            "Fleet",
            lambda i, it: root.after(0, lambda: _open_fleet(root)),
        ),
        pystray.MenuItem(
            "24h Graph",
            lambda i, it: root.after(0, lambda: _open_graph(root)),
        ),
        pystray.MenuItem("Exit", lambda i, it: root.after(0, _exit_app)),
    )
    tray_obj = pystray.Icon("AmbientCore", _tray_image(), "Connecting…", menu)
    tray_obj.run()

def _show_dashboard():
    root.deiconify()
    if os.path.exists(ICON_PATH):
        root.iconbitmap(ICON_PATH)
    root.lift()
    root.focus_force()

def _exit_app():
    _clear_alarm()
    if tray_obj:
        tray_obj.stop()
    root.destroy()
    sys.exit(0)

# ── GUI helpers ────────────────────────────────────────────────────────────────
def _alarm_color(val, default, warn_key, crit_key=None):
    if val is None or warn_key not in cfg:
        return default
    if crit_key and val >= cfg[crit_key]:
        return RED
    if val >= cfg[warn_key]:
        return YELLOW
    return default

def _make_section(parent, title, accent):
    frame = tk.Frame(parent, bg=BG)
    frame.pack(fill="x", pady=(8, 0))
    tk.Frame(frame, bg=accent, height=2).pack(fill="x")
    tk.Label(frame, text=title, font=("Segoe UI", 8, "bold"),
             fg=accent, bg=BG).pack(anchor="w", pady=(2, 0))
    body = tk.Frame(frame, bg=BG)
    body.pack(fill="x")
    return body

def _make_row(parent, label_text, default_color):
    row = tk.Frame(parent, bg=BG)
    row.pack(fill="x", pady=1)
    tk.Label(row, text=label_text, font=("Segoe UI", 9),
             fg=DIM, bg=BG, width=16, anchor="w").pack(side="left")
    lbl = tk.Label(row, text="---", font=("Segoe UI", 9, "bold"),
                   fg=default_color, bg=BG, anchor="w")
    lbl.pack(side="left")
    return lbl

# ── 24-hour graph window ───────────────────────────────────────────────────────
_mpl      = None
_graph_win = None   # single-instance guard

def _ensure_mpl():
    global _mpl
    if _mpl is not None:
        return _mpl
    try:
        import matplotlib
        matplotlib.use("TkAgg")
        import matplotlib.dates as mdates
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        _mpl = (matplotlib, mdates, Figure, FigureCanvasTkAgg)
        return _mpl
    except ImportError:
        return None

def _open_graph(master):
    """Open the graph window, or raise/focus the existing one."""
    global _graph_win
    if _graph_win is not None:
        try:
            if _graph_win.w.winfo_exists():
                _graph_win.w.lift()
                _graph_win.w.focus_force()
                return
        except Exception:
            pass
    _graph_win = GraphWindow(master)

class GraphWindow:
    def __init__(self, master):
        self.w = tk.Toplevel(master)
        self.w.title("24h Temperature — Room Sensor")
        self.w.geometry("760x440")
        self.w.configure(bg=BG)
        self.w.resizable(True, True)
        self.w.attributes("-topmost", True)
        if os.path.exists(ICON_PATH):
            self.w.iconbitmap(ICON_PATH)
        self._after_id = None
        self._build()
        self.w.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build(self):
        mpl_result = _ensure_mpl()
        if mpl_result is None:
            tk.Label(
                self.w,
                text=(
                    "matplotlib is not installed.\n\n"
                    "Run in terminal:\n"
                    "    pip install matplotlib\n\n"
                    "Then restart AmbientCore."
                ),
                font=("Segoe UI", 11), fg=RED, bg=BG, justify="center",
            ).pack(expand=True)
            return

        _, _, Figure, FigureCanvasTkAgg = mpl_result
        is_dark = cfg.get("theme", "dark") == "dark"
        fig_bg  = "#1e1e1e" if is_dark else "#f5f5f5"
        ax_bg   = "#252526" if is_dark else "#e8e8e8"

        self.fig = Figure(figsize=(7.6, 4.1), dpi=100, facecolor=fig_bg)
        self.ax  = self.fig.add_subplot(111, facecolor=ax_bg)

        self.canvas = FigureCanvasTkAgg(self.fig, master=self.w)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=8, pady=(8, 0))

        bar = tk.Frame(self.w, bg=BG)
        bar.pack(fill="x", padx=8, pady=(4, 6))
        tk.Button(
            bar, text="Open Log Folder",
            font=("Segoe UI", 9), bg=PANEL, fg=WHITE,
            relief="flat", activebackground=BORDER, activeforeground=WHITE,
            padx=8, pady=3, cursor="hand2",
            command=lambda: subprocess.Popen(["explorer", DATA_DIR]),
        ).pack(side="left")
        self.refresh_lbl = tk.Label(bar, text="", font=("Segoe UI", 8), fg=DIM, bg=BG)
        self.refresh_lbl.pack(side="right")

        self._schedule_refresh()

    def _redraw(self):
        _, mdates, _, _ = _ensure_mpl()
        is_dark = cfg.get("theme", "dark") == "dark"
        txt_col = "#d4d4d4" if is_dark else "#212121"
        line_c  = "#4fc3f7" if is_dark else "#0288d1"
        fill_c  = "#4fc3f7" if is_dark else "#0288d1"
        grid_c  = "#3c3c3c" if is_dark else "#bdbdbd"
        ax_bg   = "#252526" if is_dark else "#e8e8e8"

        ax = self.ax
        ax.clear()
        ax.set_facecolor(ax_bg)

        # Merge stored history with in-memory buffer; deduplicate by minute
        csv_data = _load_room_history()
        with _24h_lock:
            buf = list(_24h_buffer)

        seen = {}
        for ts, v in csv_data + buf:
            seen[ts.replace(second=0, microsecond=0)] = (ts, v)
        merged = sorted(seen.values())

        if len(merged) >= 2:
            xs = [p[0] for p in merged]
            ys = [p[1] for p in merged]
            ax.plot(xs, ys, color=line_c, linewidth=1.5, zorder=3)
            ax.fill_between(xs, ys, alpha=0.15, color=fill_c, zorder=2)
            ax.annotate(
                f"{ys[-1]:.1f}°C",
                xy=(xs[-1], ys[-1]),
                xytext=(-44, 8), textcoords="offset points",
                color=line_c, fontsize=9, fontweight="bold",
            )
        elif len(merged) == 1:
            xs = [p[0] for p in merged]
            ys = [p[1] for p in merged]
            ax.scatter(xs, ys, color=line_c, zorder=3, s=20)

        ax.axhline(
            cfg["room_warn"], color="#ffd54f", linewidth=1, linestyle="--",
            label=f"Warning {cfg['room_warn']:.0f}°C", zorder=4,
        )
        ax.axhline(
            cfg["room_critical"], color="#ef5350", linewidth=1, linestyle="--",
            label=f"Critical {cfg['room_critical']:.0f}°C", zorder=4,
        )

        now = datetime.now()
        ax.set_xlim(now - timedelta(hours=24), now)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=3))
        ax.tick_params(colors=txt_col, labelsize=8)
        for spine in ax.spines.values():
            spine.set_color(grid_c)
        ax.set_ylabel("Room Temperature (°C)", color=txt_col, fontsize=9)
        ax.grid(True, color=grid_c, linewidth=0.5, alpha=0.7, zorder=1)
        ax.legend(fontsize=8, facecolor=ax_bg, edgecolor=grid_c, labelcolor=txt_col)

        if not merged:
            ax.text(
                0.5, 0.5, "No data yet — waiting for sensor readings",
                transform=ax.transAxes, ha="center", va="center",
                color=txt_col, fontsize=10,
            )

        self.fig.tight_layout()
        self.canvas.draw()
        self.refresh_lbl.config(text=f"Updated {datetime.now().strftime('%H:%M:%S')}")

    def _schedule_refresh(self):
        self._redraw()
        self._after_id = self.w.after(60_000, self._schedule_refresh)

    def _on_close(self):
        global _graph_win
        if self._after_id:
            self.w.after_cancel(self._after_id)
        _graph_win = None
        self.w.destroy()


# ── Fleet dashboard ────────────────────────────────────────────────────────────
# How old the newest reading may be before a machine stops counting as live.
LIVE_SECONDS  = 120
STALE_SECONDS = 900

_fleet_win = None   # single-instance guard


def _fleet_machines():
    """This PC first, then everything collected from. Derived from the sync
    config so a machine added there appears here without further changes."""
    return [MACHINE_NAME] + [r["machine"] for r in sync.REMOTES]


def _fmt_age(seconds):
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _fmt_uptime(seconds):
    if seconds is None:
        return "---"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {rem // 60}m"


def _fmt_val(value, suffix, decimals=1):
    if value is None:
        return "---"
    return f"{value:.{decimals}f}{suffix}"


def _open_fleet(master):
    """Open the fleet window, or raise the existing one."""
    global _fleet_win
    if _fleet_win is not None:
        try:
            if _fleet_win.w.winfo_exists():
                _fleet_win.w.lift()
                _fleet_win.w.focus_force()
                return
        except Exception:
            pass
    _fleet_win = FleetWindow(master)


class FleetWindow:
    """One bucket per machine, read from the database rather than from live
    sensors, so this PC and the servers are shown through the same path."""

    def __init__(self, master):
        self.w = tk.Toplevel(master)
        self.w.title("Fleet — All Machines")
        self.w.geometry("1080x340")
        self.w.minsize(720, 320)
        self.w.configure(bg=BG)
        if os.path.exists(ICON_PATH):
            try:
                self.w.iconbitmap(ICON_PATH)
            except Exception:
                pass
        self.w.protocol("WM_DELETE_WINDOW", self._on_close)

        self._after_id = None
        self.buckets   = {}
        self._build()
        self._refresh()

    def _build(self):
        tk.Label(self.w, text="FLEET OVERVIEW", font=("Segoe UI", 11, "bold"),
                 fg=BLUE, bg=BG).pack(pady=(12, 2))
        tk.Frame(self.w, bg=BORDER, height=1).pack(fill="x", padx=12, pady=4)

        grid = tk.Frame(self.w, bg=BG)
        grid.pack(fill="both", expand=True, padx=12, pady=4)

        accents = [BLUE, GREEN, ORANGE, YELLOW, RED]
        for column, machine in enumerate(_fleet_machines()):
            grid.columnconfigure(column, weight=1, uniform="bucket")
            self.buckets[machine] = self._make_bucket(
                grid, machine, accents[column % len(accents)], column
            )

        bar = tk.Frame(self.w, bg=BG)
        bar.pack(fill="x", padx=12, pady=(0, 10))
        self.status_lbl = tk.Label(bar, text="", font=("Segoe UI", 8),
                                   fg=DIM, bg=BG)
        self.status_lbl.pack(side="left")

    def _make_bucket(self, parent, machine, accent, column):
        card = tk.Frame(parent, bg=PANEL, highlightbackground=BORDER,
                        highlightthickness=1)
        card.grid(row=0, column=column, sticky="nsew", padx=6)

        tk.Frame(card, bg=accent, height=3).pack(fill="x")
        tk.Label(card, text=machine, font=("Segoe UI", 10, "bold"),
                 fg=accent, bg=PANEL, anchor="w").pack(
                     fill="x", padx=10, pady=(8, 0))

        state = tk.Label(card, text="", font=("Segoe UI", 8),
                         fg=DIM, bg=PANEL, anchor="w")
        state.pack(fill="x", padx=10, pady=(0, 6))

        rows = {}
        for key, label in (
            ("cpu_usage",  "CPU"),
            ("cpu_temp",   "CPU temp"),
            ("ram_usage",  "Memory"),
            ("disk_usage", "Disk"),
            ("uptime_s",   "Uptime"),
            ("room_temp",  "Room"),
            ("gpu_temp",   "GPU temp"),
        ):
            row = tk.Frame(card, bg=PANEL)
            row.pack(fill="x", padx=10, pady=1)
            tk.Label(row, text=label, font=("Segoe UI", 9), fg=DIM,
                     bg=PANEL, width=10, anchor="w").pack(side="left")
            value = tk.Label(row, text="---", font=("Segoe UI", 9, "bold"),
                             fg=WHITE, bg=PANEL, anchor="w")
            value.pack(side="left")
            rows[key] = value

        return {"card": card, "state": state, "rows": rows}

    def _refresh(self):
        now = time.time()
        for machine, bucket in self.buckets.items():
            try:
                latest = storage.latest(DB_PATH, machine)
            except Exception:
                latest = None

            if latest is None:
                bucket["state"].config(text="no readings yet", fg=DIM)
                for lbl in bucket["rows"].values():
                    lbl.config(text="---", fg=DIM)
                continue

            seen_at, values = latest
            age = now - seen_at.timestamp()
            if age <= LIVE_SECONDS:
                bucket["state"].config(
                    text=f"live · {seen_at.strftime('%H:%M:%S')}", fg=GREEN)
            elif age <= STALE_SECONDS:
                bucket["state"].config(text=f"last seen {_fmt_age(age)}", fg=YELLOW)
            else:
                # Say when it was last heard from rather than showing the old
                # numbers as if they were current.
                bucket["state"].config(text=f"offline · {_fmt_age(age)}", fg=RED)

            stale = age > STALE_SECONDS
            self._fill(bucket["rows"], values, stale)

        self.status_lbl.config(
            text=f"Updated {datetime.now().strftime('%H:%M:%S')} · "
                 f"collecting every {SYNC_INTERVAL}s"
        )
        self._after_id = self.w.after(5000, self._refresh)

    def _fill(self, rows, values, stale):
        shown = {
            "cpu_usage":  _fmt_val(values.get("cpu_usage"),  "%"),
            "cpu_temp":   _fmt_val(values.get("cpu_temp"),   "°C"),
            "ram_usage":  _fmt_val(values.get("ram_usage"),  "%"),
            "disk_usage": _fmt_val(values.get("disk_usage"), "%"),
            "uptime_s":   _fmt_uptime(values.get("uptime_s")),
            "room_temp":  _fmt_val(values.get("room_temp"),  "°C"),
            "gpu_temp":   _fmt_val(values.get("gpu_temp"),   "°C"),
        }
        colors = {
            "cpu_usage":  _alarm_color(values.get("cpu_usage"), WHITE, "cpu_usage_warn"),
            "cpu_temp":   WHITE,
            "ram_usage":  _alarm_color(values.get("ram_usage"), WHITE, "ram_warn"),
            "disk_usage": WHITE,
            "uptime_s":   WHITE,
            "room_temp":  _alarm_color(values.get("room_temp"), WHITE,
                                       "room_warn", "room_critical"),
            "gpu_temp":   _alarm_color(values.get("gpu_temp"), WHITE, "gpu_warn"),
        }
        for key, lbl in rows.items():
            text = shown.get(key, "---")
            # Dim everything on a machine that has gone quiet, so old numbers
            # are never mistaken for current ones.
            lbl.config(text=text, fg=DIM if (stale or text == "---")
                       else colors.get(key, WHITE))

    def _on_close(self):
        global _fleet_win
        if self._after_id:
            self.w.after_cancel(self._after_id)
        _fleet_win = None
        self.w.destroy()


# ── Dashboard ──────────────────────────────────────────────────────────────────
class Dashboard:
    def __init__(self, master):
        self.root      = master
        self._tick_id  = None
        self._log_cnt  = 0
        master.title("System & Climate Monitor")
        master.geometry("400x680")
        master.configure(bg=BG)
        master.resizable(False, False)
        master.attributes("-topmost", True)
        master.protocol("WM_DELETE_WINDOW", master.withdraw)
        self._build()
        self._tick()

    def _build(self):
        tk.Label(self.root, text="SYSTEM & CLIMATE MONITOR",
                 font=("Segoe UI", 11, "bold"), fg=BLUE, bg=BG).pack(pady=(12, 2))
        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x", padx=12, pady=4)

        content = tk.Frame(self.root, bg=BG)
        content.pack(fill="both", expand=True, padx=12)

        s = _make_section(content, "ELECTRICAL CONNECTIONS", BLUE)
        self.e_temp = _make_row(s, "Temperature", BLUE)
        self.e_hum  = _make_row(s, "Humidity",    GREEN)
        self.e_batt = _make_row(s, "Battery",     DIM)

        s = _make_section(content, "CPU", ORANGE)
        self.cpu_usage = _make_row(s, "Usage",       ORANGE)
        self.cpu_temp  = _make_row(s, "Temperature", ORANGE)

        s = _make_section(content, "GPU (NVIDIA)", RED)
        self.gpu_temp  = _make_row(s, "Temperature", RED)
        self.gpu_usage = _make_row(s, "Usage",       RED)

        s = _make_section(content, "MEMORY (RAM)", GREEN)
        self.ram_usage = _make_row(s, "Usage",       GREEN)
        self.ram_temp  = _make_row(s, "Temperature", DIM)

        s = _make_section(content, "DISK  (C:\\)", YELLOW)
        self.disk_usage = _make_row(s, "Usage",       YELLOW)
        self.disk_temp  = _make_row(s, "Temperature", DIM)

        self.fan_body = _make_section(content, "FANS", DIM)
        self.fan_rows = {}

        self.lhm_lbl = tk.Label(
            content, text="", font=("Segoe UI", 8), fg=DIM, bg=BG,
            wraplength=370, justify="left",
        )
        self.lhm_lbl.pack(anchor="w", pady=(10, 0))

        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=12, pady=(4, 10))
        self.status_lbl = tk.Label(bar, text="Connecting…",
                                   font=("Segoe UI", 8), fg=DIM, bg=BG)
        self.status_lbl.pack(side="left")
        tk.Button(
            bar, text="Graph", font=("Segoe UI", 9),
            bg=PANEL, fg=WHITE, relief="flat",
            activebackground=BORDER, activeforeground=WHITE,
            padx=8, pady=3, cursor="hand2",
            command=lambda: _open_graph(self.root),
        ).pack(side="right", padx=(4, 0))
        tk.Button(
            bar, text="Fleet", font=("Segoe UI", 9),
            bg=PANEL, fg=WHITE, relief="flat",
            activebackground=BORDER, activeforeground=WHITE,
            padx=8, pady=3, cursor="hand2",
            command=lambda: _open_fleet(self.root),
        ).pack(side="right", padx=(4, 0))
        tk.Button(
            bar, text="⚙  Settings", font=("Segoe UI", 9),
            bg=PANEL, fg=WHITE, relief="flat",
            activebackground=BORDER, activeforeground=WHITE,
            padx=8, pady=3, cursor="hand2",
            command=lambda: SettingsWindow(self.root, self),
        ).pack(side="right")

    def _tick(self):
        self._refresh()
        _refresh_tray()
        self._log_cnt += 1
        if self._log_cnt >= 30:
            _log_reading()
            self._log_cnt = 0
        self._tick_id = self.root.after(1000, self._tick)

    def rebuild(self):
        """Destroy all widgets, reload theme, and recreate everything."""
        if self._tick_id:
            self.root.after_cancel(self._tick_id)
            self._tick_id = None
        for w in self.root.winfo_children():
            w.destroy()
        _load_theme()
        self.root.configure(bg=BG)
        self._build()
        self._tick()

    def _refresh(self):
        s = sensors

        room_t = s["room_temp"]
        room_h = s["room_hum"]
        room_b = s["room_batt"]

        if room_t is not None:
            tc = _alarm_color(room_t, BLUE, "room_warn", "room_critical")
            self.e_temp.config(text=f"{room_t:.1f}°C", fg=tc)
            self.status_lbl.config(text="● Connected", fg=GREEN)
            if room_t >= cfg["room_critical"] and cfg.get("sound_alarm", True):
                _trigger_alarm()
            else:
                _clear_alarm()
        else:
            self.e_temp.config(text="Reconnecting…", fg=DIM)
            self.status_lbl.config(text="● Reconnecting", fg=DIM)
            _clear_alarm()

        self.e_hum.config(text=f"{room_h}%" if room_h is not None else "---")
        if room_b is not None:
            pct = max(0, min(100, int((room_b - 2500) / 600 * 100)))
            self.e_batt.config(text=f"{room_b} mV  (~{pct}%)")

        cu = s["cpu_usage"]
        self.cpu_usage.config(
            text=f"{cu:.0f}%" if cu is not None else "---",
            fg=_alarm_color(cu, ORANGE, "cpu_usage_warn"),
        )
        ct = s["cpu_temp"]
        self.cpu_temp.config(
            text=f"{ct:.1f}°C" if ct is not None else "N/A",
            fg=ORANGE if ct is not None else DIM,
        )

        gt = s["gpu_temp"]
        self.gpu_temp.config(
            text=f"{gt:.0f}°C" if gt is not None else "N/A",
            fg=_alarm_color(gt, RED, "gpu_warn") if gt is not None else DIM,
        )
        gu = s["gpu_usage"]
        self.gpu_usage.config(text=f"{gu:.0f}%" if gu is not None else "N/A")

        ru = s["ram_usage"]
        self.ram_usage.config(
            text=f"{ru:.0f}%" if ru is not None else "---",
            fg=_alarm_color(ru, GREEN, "ram_warn"),
        )
        ram_t = s["ram_temp"]
        self.ram_temp.config(
            text=f"{ram_t:.1f}°C" if ram_t is not None else "N/A",
            fg=WHITE if ram_t is not None else DIM,
        )

        du = s["disk_usage"]
        self.disk_usage.config(text=f"{du:.0f}%" if du is not None else "---")
        disk_t = s["disk_temp"]
        self.disk_temp.config(
            text=f"{disk_t:.0f}°C" if disk_t is not None else "N/A",
            fg=WHITE if disk_t is not None else DIM,
        )

        fans = s["fans"]
        for name in list(self.fan_rows):
            if name not in fans and name != "__none__":
                self.fan_rows[name][0].destroy()
                del self.fan_rows[name]

        if fans:
            if "__none__" in self.fan_rows:
                self.fan_rows["__none__"][0].destroy()
                del self.fan_rows["__none__"]
            for name, rpm in fans.items():
                if name not in self.fan_rows:
                    f = tk.Frame(self.fan_body, bg=BG)
                    f.pack(fill="x", pady=1)
                    tk.Label(f, text=name[:16], font=("Segoe UI", 9),
                             fg=DIM, bg=BG, width=16, anchor="w").pack(side="left")
                    lbl = tk.Label(f, text=f"{rpm} RPM",
                                   font=("Segoe UI", 9, "bold"), fg=WHITE, bg=BG)
                    lbl.pack(side="left")
                    self.fan_rows[name] = (f, lbl)
                else:
                    self.fan_rows[name][1].config(text=f"{rpm} RPM")
        else:
            if "__none__" not in self.fan_rows:
                f = tk.Frame(self.fan_body, bg=BG)
                f.pack(fill="x", pady=1)
                lbl = tk.Label(f, text="N/A  (requires LibreHardwareMonitor)",
                               font=("Segoe UI", 9), fg=DIM, bg=BG)
                lbl.pack(anchor="w")
                self.fan_rows["__none__"] = (f, lbl)

        if s["lhm_active"]:
            self.lhm_lbl.config(
                text="✓  LibreHardwareMonitor active — full sensor data",
                fg="#3c7a3c",
            )
        else:
            self.lhm_lbl.config(
                text=(
                    "ℹ  CPU / RAM / Disk temps and fan speeds require LibreHardwareMonitor.\n"
                    "    Download free from github.com/LibreHardwareMonitor — just run it."
                ),
                fg="#6a6a9a",
            )


# ── Settings window ────────────────────────────────────────────────────────────
class SettingsWindow:
    def __init__(self, parent, dashboard=None):
        self._dashboard = dashboard
        self.w = tk.Toplevel(parent)
        self.w.title("Settings")
        self.w.geometry("340x470")
        self.w.configure(bg=BG)
        self.w.attributes("-topmost", True)
        self.w.resizable(False, False)
        if os.path.exists(ICON_PATH):
            self.w.iconbitmap(ICON_PATH)
        self.w.grab_set()
        self._build()

    def _build(self):
        tk.Label(self.w, text="ALARM THRESHOLDS",
                 font=("Segoe UI", 10, "bold"), fg=BLUE, bg=BG).pack(pady=(12, 4))
        tk.Frame(self.w, bg=BORDER, height=1).pack(fill="x", padx=14, pady=4)

        fields = [
            ("Room Temp — Warning (°C)",  "room_warn",      YELLOW),
            ("Room Temp — Critical (°C)", "room_critical",  RED),
            ("GPU Temp — Warning (°C)",   "gpu_warn",       RED),
            ("CPU Usage — Warning (%)",   "cpu_usage_warn", ORANGE),
            ("RAM Usage — Warning (%)",   "ram_warn",       GREEN),
        ]
        self.vars = {}
        for label, key, color in fields:
            row = tk.Frame(self.w, bg=BG)
            row.pack(fill="x", padx=16, pady=5)
            tk.Label(row, text=label, font=("Segoe UI", 9),
                     fg=color, bg=BG, width=28, anchor="w").pack(side="left")
            v = tk.StringVar(value=str(cfg[key]))
            tk.Entry(row, textvariable=v, width=7,
                     bg=PANEL, fg=WHITE, insertbackground=WHITE,
                     relief="flat").pack(side="left", padx=4)
            self.vars[key] = v

        self.sound_var = tk.BooleanVar(value=cfg.get("sound_alarm", True))
        tk.Checkbutton(
            self.w,
            text="Enable voice + beep alarm at Critical temp",
            variable=self.sound_var,
            font=("Segoe UI", 9), fg=WHITE, bg=BG,
            selectcolor=PANEL, activebackground=BG, activeforeground=WHITE,
        ).pack(anchor="w", padx=16, pady=(8, 0))

        tk.Label(self.w,
                 text="Warning → yellow   │   Critical → red + repeating voice alarm",
                 font=("Segoe UI", 8), fg=DIM, bg=BG).pack(pady=(4, 0))

        # Theme
        tk.Frame(self.w, bg=BORDER, height=1).pack(fill="x", padx=14, pady=(12, 4))
        tk.Label(self.w, text="THEME",
                 font=("Segoe UI", 10, "bold"), fg=BLUE, bg=BG).pack(pady=(0, 4))
        theme_row = tk.Frame(self.w, bg=BG)
        theme_row.pack(pady=(0, 4))
        self.theme_var = tk.StringVar(value=cfg.get("theme", "dark"))
        for label, val in (("Dark", "dark"), ("Light", "light")):
            tk.Radiobutton(
                theme_row, text=label, variable=self.theme_var, value=val,
                font=("Segoe UI", 9), fg=WHITE, bg=BG,
                selectcolor=PANEL, activebackground=BG, activeforeground=WHITE,
            ).pack(side="left", padx=20)

        tk.Button(self.w, text="Save", font=("Segoe UI", 9, "bold"),
                  bg=BLUE, fg="#000", relief="flat", padx=16, pady=4,
                  cursor="hand2", command=self._save).pack(pady=(14, 8))

    def _save(self):
        try:
            vals = {k: float(v.get()) for k, v in self.vars.items()}
        except ValueError:
            messagebox.showerror("Invalid Input", "All values must be numbers.", parent=self.w)
            return
        if vals["room_warn"] >= vals["room_critical"]:
            messagebox.showerror(
                "Invalid Input", "Warning must be less than Critical.", parent=self.w
            )
            return
        theme_changed = cfg.get("theme", "dark") != self.theme_var.get()
        cfg.update(vals)
        cfg["sound_alarm"] = self.sound_var.get()
        cfg["theme"]       = self.theme_var.get()
        save_cfg()
        self.w.destroy()
        if theme_changed and self._dashboard:
            self._dashboard.rebuild()


# ── First-run setup (only triggers when running as a compiled .exe) ────────────
def _first_run_setup():
    import winreg as _wr
    import ctypes

    # Kept outside the app folder: rebuilding the exe wipes dist\, and a
    # marker living there would make every rebuild show this dialog again.
    # The prompt blocks before the widget starts, so a missed one leaves the
    # app running and recording nothing.
    marker = os.path.join(DATA_DIR, ".setup_done")
    if os.path.exists(marker) or os.path.exists(os.path.join(_DIR, ".setup_done")):
        return

    resp = ctypes.windll.user32.MessageBoxW(
        0,
        "Welcome to AmbientCore!\n\n"
        "Would you like to:\n"
        "  • Start AmbientCore automatically with Windows\n"
        "  • Add a shortcut to your Desktop\n",
        "AmbientCore Setup",
        0x00000024,
    )
    if resp == 6:
        cmd = f'"{sys.executable}"'
        try:
            key = _wr.OpenKey(
                _wr.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0, _wr.KEY_SET_VALUE,
            )
            _wr.SetValueEx(key, "AmbientCore", 0, _wr.REG_SZ, cmd)
            _wr.CloseKey(key)
        except Exception:
            pass

        try:
            key2 = _wr.OpenKey(
                _wr.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            )
            desktop = os.path.expandvars(_wr.QueryValueEx(key2, "Desktop")[0])
            _wr.CloseKey(key2)
        except Exception:
            desktop = os.path.join(os.path.expanduser("~"), "Desktop")

        lnk  = os.path.join(desktop, "AmbientCore.lnk")
        icon = os.path.join(_BUNDLE, "icon.ico")
        vbs  = (
            'Set sh = WScript.CreateObject("WScript.Shell")\n'
            f'Set lnk = sh.CreateShortcut("{lnk}")\n'
            f'lnk.TargetPath = "{sys.executable}"\n'
            f'lnk.WorkingDirectory = "{_DIR}"\n'
            f'lnk.IconLocation = "{icon}"\n'
            'lnk.Description = "AmbientCore - Environment & Hardware Monitor"\n'
            "lnk.Save\n"
        )
        vbs_path = os.path.join(_DIR, "_tmp.vbs")
        try:
            with open(vbs_path, "w") as f:
                f.write(vbs)
            subprocess.run(
                ["cscript", "//nologo", vbs_path],
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
        finally:
            if os.path.exists(vbs_path):
                os.remove(vbs_path)

    open(marker, "w").close()


# ── Entry point ────────────────────────────────────────────────────────────────

_ERROR_ALREADY_EXISTS = 183
_instance_mutex = None   # module-level: keep the handle alive for the process lifetime


def _ensure_single_instance():
    """Exit if AmbientCore is already running.

    The startup entry and the desktop shortcut can both fire, and every extra
    copy writes to the same CSV.
    """
    global _instance_mutex
    try:
        _instance_mutex = ctypes.windll.kernel32.CreateMutexW(
            None, False, "Local\\AmbientCore_SingleInstance"
        )
        if ctypes.windll.kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
            sys.exit(0)
    except Exception:
        pass   # never let the guard stop the app from starting


_ensure_single_instance()


def _init_storage():
    """Prepare the database, fold in any old CSV history, trim what's stale."""
    try:
        storage.init(DB_PATH)
        # One-time import of the daily CSVs this app used to write. Marked in
        # meta so it only runs once, though the upserts make it safe anyway.
        # Only mark it done if files were actually found — otherwise a folder
        # that is briefly unreadable would skip the import permanently.
        if not storage.get_meta(DB_PATH, "csv_imported"):
            files, rows = storage.import_csv_dir(DB_PATH, LOG_DIR, MACHINE_NAME)
            if files:
                storage.set_meta(DB_PATH, "csv_imported", f"{files} files, {rows} rows")
        # Compaction frees pages but doesn't shrink the file, so reclaim the
        # space only on the runs that actually collapsed something.
        if storage.compact(DB_PATH):
            storage.vacuum(DB_PATH)
    except Exception:
        # Must not stop the widget starting, but must not vanish either.
        _note_error("init_storage")


_init_storage()

# Tell Windows this is a standalone app so it uses our icon in the taskbar
# instead of grouping the window under python.exe
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AmbientCore.Widget.1")
except Exception:
    pass

ERROR_LOG = os.path.join(DATA_DIR, "error.log")


def _log_exception(exc_type, exc_value, exc_tb):
    """Record an unhandled exception from a Tk callback.

    A windowed build has nowhere to print, so without this a failing callback
    silently stops the timer that drives refresh and logging, and the app
    looks alive while recording nothing.
    """
    import traceback
    try:
        with open(ERROR_LOG, "a") as f:
            f.write(f"\n--- {datetime.now():%Y-%m-%d %H:%M:%S} ---\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
    except Exception:
        pass


sys.excepthook = _log_exception

root = tk.Tk()
root.report_callback_exception = _log_exception
if os.path.exists(ICON_PATH):
    root.iconbitmap(ICON_PATH)
root.withdraw()

if getattr(sys, "frozen", False):
    _first_run_setup()

dashboard = Dashboard(root)
root.deiconify()
if os.path.exists(ICON_PATH):
    root.iconbitmap(ICON_PATH)

threading.Thread(target=run_ble,   daemon=True).start()
threading.Thread(target=run_stats, daemon=True).start()
threading.Thread(target=run_tray,  daemon=True).start()
threading.Thread(target=run_sync,  daemon=True).start()

root.mainloop()
