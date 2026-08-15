"""
AmbientCore — collect readings from the other machines.

Each server keeps its own database and is the authority on its own history.
This module reaches out over Tailscale SSH, asks for everything recorded
since the last successful collection, and merges it in.

Two properties make this safe to run at any time:

  * Rows upsert on (machine, timestamp), so collecting the same window twice
    can neither duplicate nor blank a reading.
  * The watermark only moves after rows are stored. A failed or partial
    collection is retried from where it left off rather than skipped, which
    is what lets a server that was unreachable for days backfill in full.

Collection is read-only on the server side.
"""

import os
import json
import shlex
import socket
import subprocess

import storage

# Machines to collect from, by Tailscale name. The name is also the machine
# key in the database, so these must match what each agent reports.
REMOTES = [
    {"machine": "local-srv-air",  "host": "100.126.46.101", "user": "kadmin"},
    {"machine": "local-srv-desk", "host": "100.100.26.19",  "user": "kadmin"},
]

AGENT_DIR   = "~/ambientcore"
SSH_TIMEOUT = 30
BATCH_LIMIT = 20000


def _ssh_exe():
    """Prefer the OpenSSH client shipped with Windows over anything on PATH,
    so a frozen build behaves the same as a source run."""
    builtin = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe"
    )
    return builtin if os.path.exists(builtin) else "ssh"


def fetch(remote, since_ts, limit=BATCH_LIMIT):
    """Ask one machine for readings after `since_ts`. Returns a list of rows.

    Raises on any failure — the caller leaves the watermark alone so the same
    window is retried next round.
    """
    cmd = (
        f"cd {AGENT_DIR} && python3 agent.py "
        f"--machine {shlex.quote(remote['machine'])} "
        f"--export-since {float(since_ts):.0f}"
    )
    proc = subprocess.run(
        [
            _ssh_exe(),
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={SSH_TIMEOUT}",
            "-o", "StrictHostKeyChecking=accept-new",
            f"{remote['user']}@{remote['host']}",
            cmd,
        ],
        capture_output=True, text=True, timeout=SSH_TIMEOUT * 2,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "ssh failed").strip().splitlines()[-1])

    payload = json.loads(proc.stdout)
    return payload.get("rows", [])


def collect_one(db_path, remote):
    """Collect from one machine. Returns (rows_stored, error_or_None)."""
    machine = remote["machine"]
    key     = f"synced_through:{machine}"
    since   = float(storage.get_meta(db_path, key, 0) or 0)

    try:
        rows = fetch(remote, since)
    except Exception as exc:
        return 0, str(exc)

    if not rows:
        return 0, None

    stored = storage.record_many(db_path, machine, [(ts, vals) for ts, vals in rows])
    # Only now is it safe to move the watermark.
    storage.set_meta(db_path, key, max(ts for ts, _ in rows))
    return stored, None


def collect_all(db_path, remotes=None):
    """Collect from every configured machine. Returns {machine: (stored, error)}.

    One unreachable machine never blocks the others.
    """
    results = {}
    for remote in remotes if remotes is not None else REMOTES:
        try:
            results[remote["machine"]] = collect_one(db_path, remote)
        except Exception as exc:
            results[remote["machine"]] = (0, str(exc))
    return results


def local_machine():
    return socket.gethostname().lower()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Collect readings from the servers")
    ap.add_argument("--db", default=os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
        "AmbientCore", "ambientcore.db"))
    ap.add_argument("--reset", action="store_true",
                    help="forget the watermarks and collect full history")
    args = ap.parse_args()

    storage.init(args.db)
    if args.reset:
        for r in REMOTES:
            storage.set_meta(args.db, f"synced_through:{r['machine']}", 0)
        print("watermarks reset")

    for machine, (stored, err) in collect_all(args.db).items():
        if err:
            print(f"{machine:16} FAILED  {err}")
        else:
            mark = storage.get_meta(args.db, f"synced_through:{machine}")
            print(f"{machine:16} +{stored} rows (through {mark})")
