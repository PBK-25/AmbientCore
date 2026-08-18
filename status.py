#!/usr/bin/env python3
"""
AmbientCore — status check.

Prints what the app is doing right now: what each machine last reported,
whether Telegram is configured, and the outcome of the last notifier pass.

    python status.py

Useful when the app looks healthy but you want to know whether it is
actually recording and actually able to send.
"""

import os
import sys
import time
import sqlite3
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import storage
import notify

DATA_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share"),
    "AmbientCore",
)
DB_PATH = os.path.join(DATA_DIR, "ambientcore.db")


def _age(seconds):
    if seconds < 60:
        return str(int(seconds)) + "s ago"
    if seconds < 3600:
        return str(int(seconds // 60)) + "m ago"
    if seconds < 86400:
        return str(int(seconds // 3600)) + "h ago"
    return str(int(seconds // 86400)) + "d ago"


def main():
    print("data dir :", DATA_DIR)
    print("database :", "present" if os.path.exists(DB_PATH) else "MISSING")
    if not os.path.exists(DB_PATH):
        return 1

    print()
    print("machines")
    now = time.time()
    for machine in storage.machines(DB_PATH):
        seen = storage.latest(DB_PATH, machine)
        if not seen:
            print("  %-16s no readings" % machine)
            continue
        age = now - seen[0].timestamp()
        state = "live" if age <= 300 else _age(age)
        print("  %-16s %s  (%s)" % (
            machine, seen[0].strftime("%Y-%m-%d %H:%M:%S"), state))

    print()
    print("telegram")
    print("  token      :", "present" if notify.load_token(DATA_DIR) else "MISSING")
    chat = notify.load_chat_id(DATA_DIR)
    print("  chat id    :", "set" if chat else "MISSING")
    print("  credentials:", notify.token_path(DATA_DIR))

    conn = sqlite3.connect(DB_PATH)
    rows = dict(conn.execute(
        "SELECT key,value FROM meta WHERE key IN "
        "('notify_last_run','notify_last_error','daily_snapshot_sent')"))
    print("  last pass  :", rows.get("notify_last_run", "never"))
    if rows.get("notify_last_error"):
        print("  last error :", rows["notify_last_error"])
    print("  snapshot   :", rows.get("daily_snapshot_sent", "not sent yet"))

    active = conn.execute(
        "SELECT key,value FROM meta WHERE key LIKE 'alert:%' AND value='1'").fetchall()
    print()
    print("active alerts:", len(active))
    for key, _ in active:
        print("  " + key.split(":", 1)[1])

    return 0


if __name__ == "__main__":
    sys.exit(main())
