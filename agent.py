#!/usr/bin/env python3
"""
AmbientCore — Linux agent.

Records this machine's metrics to a local SQLite database, using the same
schema as the Windows widget. The database on each server is that machine's
own history and is kept whether or not the workstation is running; the
workstation merges from it later.

Deliberately dependency-free: everything is read from /proc and /sys, so no
pip install and no virtualenv are needed on the server.

Run directly for a one-off reading:

    python3 agent.py --once

Or as a service (see agent_install.md):

    python3 agent.py
"""

import os
import sys
import time
import socket
import argparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import storage

INTERVAL_SECONDS = 30
DEFAULT_DB = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "ambientcore", "ambientcore.db",
)


# ── Metric readers ─────────────────────────────────────────────────────────────
def _uptime_seconds():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except Exception:
        return None


def _read_cpu_times():
    """Return (idle, total) jiffies from the aggregate CPU line."""
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("cpu "):
                    parts = [float(x) for x in line.split()[1:]]
                    idle  = parts[3] + (parts[4] if len(parts) > 4 else 0)
                    return idle, sum(parts)
    except Exception:
        pass
    return None, None


def _cpu_usage(sample_seconds=1.0):
    """Percentage busy, measured over a short window.

    /proc/stat is cumulative since boot, so a single read says nothing about
    right now — two reads a moment apart are required.
    """
    idle1, total1 = _read_cpu_times()
    if idle1 is None:
        return None
    time.sleep(sample_seconds)
    idle2, total2 = _read_cpu_times()
    if idle2 is None or total2 == total1:
        return None
    return round((1.0 - (idle2 - idle1) / (total2 - total1)) * 100.0, 2)


def _ram_usage():
    """Percentage of RAM in use, matching what `free` reports as used."""
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, rest = line.partition(":")
                info[key] = float(rest.split()[0])       # kB
        total     = info.get("MemTotal")
        available = info.get("MemAvailable")
        if not total or available is None:
            return None
        return round((total - available) / total * 100.0, 2)
    except Exception:
        return None


def _disk_usage(path="/"):
    """Percentage used, matching what `df` prints.

    df excludes root-reserved blocks from the total, so counting them would
    show a few percent more than the number visible in a terminal.
    """
    try:
        st    = os.statvfs(path)
        used  = (st.f_blocks - st.f_bfree) * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        if used + avail == 0:
            return None
        return round(used / (used + avail) * 100.0, 2)
    except Exception:
        return None


def _cpu_temp():
    """Read CPU temperature from the thermal zones.

    Uses /sys/class/thermal rather than lm-sensors: it is present on both
    servers, needs no package, and needs no root.
    """
    best = None
    try:
        base = "/sys/class/thermal"
        for zone in sorted(os.listdir(base)):
            if not zone.startswith("thermal_zone"):
                continue
            zdir = os.path.join(base, zone)
            try:
                with open(os.path.join(zdir, "type")) as f:
                    ztype = f.read().strip().lower()
                with open(os.path.join(zdir, "temp")) as f:
                    milli = float(f.read().strip())
            except Exception:
                continue

            temp = milli / 1000.0
            if not (-50 < temp < 150):      # ignore obviously bogus zones
                continue
            # Prefer a package/core sensor; otherwise keep the hottest zone.
            if any(k in ztype for k in ("pkg", "package", "core", "cpu", "x86")):
                return round(temp, 1)
            if best is None or temp > best:
                best = temp
    except Exception:
        pass
    return round(best, 1) if best is not None else None


def read_metrics():
    """One full sample. Missing values come back as None and store as blanks."""
    return {
        "cpu_usage":  _cpu_usage(),
        "cpu_temp":   _cpu_temp(),
        "ram_usage":  _ram_usage(),
        "disk_usage": _disk_usage(),
        "uptime_s":   _uptime_seconds(),
    }


# ── Main loop ──────────────────────────────────────────────────────────────────
def run(db_path, machine, interval, once=False):
    storage.init(db_path)
    while True:
        started = time.time()
        try:
            storage.record(db_path, machine, time.time(), read_metrics())
        except Exception as exc:
            print(f"record failed: {exc}", file=sys.stderr, flush=True)

        try:
            storage.compact(db_path)
        except Exception:
            pass

        if once:
            return
        # Subtract the work already done so the cadence stays on interval:
        # reading CPU usage alone costs a second.
        time.sleep(max(1.0, interval - (time.time() - started)))


def export_since(db_path, machine, since_ts, limit=50000):
    """Print readings newer than `since_ts` as JSON, oldest first.

    This is what the workstation calls over SSH to collect a machine's
    history. It only reads, so a collection run can never disturb the
    server's own record.
    """
    import json
    storage.init(db_path)
    rows = storage.rows_since(db_path, machine, since_ts, limit=limit)
    json.dump({"machine": machine, "rows": rows}, sys.stdout)
    sys.stdout.write("\n")


def main():
    ap = argparse.ArgumentParser(description="AmbientCore Linux agent")
    ap.add_argument("--db",       default=DEFAULT_DB, help="database path")
    ap.add_argument("--machine",  default=socket.gethostname().lower(),
                    help="machine name; must match the Tailscale name")
    ap.add_argument("--interval", type=float, default=INTERVAL_SECONDS)
    ap.add_argument("--once",     action="store_true",
                    help="take a single reading and exit")
    ap.add_argument("--export-since", type=float, metavar="TS",
                    help="print readings after this epoch as JSON, then exit")
    args = ap.parse_args()

    if args.export_since is not None:
        export_since(args.db, args.machine, args.export_since)
        return

    if args.once:
        print(f"machine : {args.machine}")
        print(f"database: {args.db}")
        for k, v in read_metrics().items():
            print(f"  {k:11} = {v}")

    run(args.db, args.machine, args.interval, once=args.once)


if __name__ == "__main__":
    main()
