"""
AmbientCore — SQLite storage.

One database file replaces the daily CSV files.

Rows are keyed on (machine, timestamp), so readings pushed from the Linux
servers later land in the same table with no migration. Writes are upserts:
sending the same row twice can never duplicate or lose it, which is what
makes merging a server's backlog safe after this PC has been off.

Timestamps are stored as UTC epoch seconds and converted to local time only
when something is displayed.
"""

import os
import csv
import sqlite3
from datetime import datetime, timedelta

# ── Layout ─────────────────────────────────────────────────────────────────────
METRICS = [
    "room_temp", "room_hum", "room_batt_mv",
    "cpu_usage", "cpu_temp",
    "gpu_temp", "gpu_usage",
    "ram_usage", "disk_usage",
    "uptime_s",
]

# Keep every reading for a week, then average into 5-minute buckets. Without
# this the file grows forever; with it, it settles at a few MB.
FULL_RES_DAYS  = 7
BUCKET_SECONDS = 300

# Built from METRICS so the table and the metric list can never drift apart.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    machine TEXT    NOT NULL,
    ts      INTEGER NOT NULL,               -- UTC epoch seconds
    {columns},
    PRIMARY KEY (machine, ts)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
""".format(columns=",\n    ".join(f"{m} REAL" for m in METRICS))


# ── Connection ─────────────────────────────────────────────────────────────────
def _connect(db_path):
    """Open a connection. One per call — the app writes from the UI thread but
    reads from others, and this sidesteps SQLite's thread affinity entirely."""
    conn = sqlite3.connect(db_path, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with _connect(db_path) as conn:
        conn.executescript(_SCHEMA)
        # Add any metric introduced since this database was created. Existing
        # rows get NULL for it, which reads the same as a sensor that wasn't
        # present — no rebuild or export/import needed.
        have = {r[1] for r in conn.execute("PRAGMA table_info(readings)")}
        for m in METRICS:
            if m not in have:
                conn.execute(f"ALTER TABLE readings ADD COLUMN {m} REAL")


def get_meta(db_path, key, default=None):
    with _connect(db_path) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(db_path, key, value):
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


# ── Writing ────────────────────────────────────────────────────────────────────
def _upsert_sql():
    cols   = ["machine", "ts"] + METRICS
    holes  = ",".join("?" * len(cols))
    # COALESCE keeps an existing value when the incoming row has a gap, so a
    # partial re-send never blanks out data already stored.
    updates = ",".join(f"{m}=COALESCE(excluded.{m},{m})" for m in METRICS)
    return (
        f"INSERT INTO readings({','.join(cols)}) VALUES({holes}) "
        f"ON CONFLICT(machine,ts) DO UPDATE SET {updates}"
    )


def record(db_path, machine, ts, values):
    """Store one reading. `ts` is a UTC epoch int, `values` a metric->number dict."""
    row = [machine, int(ts)] + [values.get(m) for m in METRICS]
    with _connect(db_path) as conn:
        conn.execute(_upsert_sql(), row)


def record_many(db_path, machine, rows):
    """Bulk version of record(). `rows` is an iterable of (ts, values-dict)."""
    payload = [[machine, int(ts)] + [v.get(m) for m in METRICS] for ts, v in rows]
    if not payload:
        return 0
    with _connect(db_path) as conn:
        conn.executemany(_upsert_sql(), payload)
    return len(payload)


# ── Reading ────────────────────────────────────────────────────────────────────
def history(db_path, metric, hours=24, machine=None):
    """Return [(local datetime, value)] for one metric, oldest first.

    Rows where the metric is blank are skipped — a missing sensor should be a
    gap in the line, not a zero.
    """
    if metric not in METRICS:
        raise ValueError(f"unknown metric: {metric}")

    cutoff = int((datetime.now() - timedelta(hours=hours)).timestamp())
    sql    = f"SELECT ts,{metric} FROM readings WHERE ts>=? AND {metric} IS NOT NULL"
    args   = [cutoff]
    if machine:
        sql += " AND machine=?"
        args.append(machine)
    sql += " ORDER BY ts"

    with _connect(db_path) as conn:
        rows = conn.execute(sql, args).fetchall()
    return [(datetime.fromtimestamp(ts), val) for ts, val in rows]


def latest(db_path, machine):
    """Most recent reading for one machine as (local datetime, values-dict),
    or None. This is what each dashboard bucket shows."""
    cols = ",".join(METRICS)
    with _connect(db_path) as conn:
        row = conn.execute(
            f"SELECT ts,{cols} FROM readings WHERE machine=? ORDER BY ts DESC LIMIT 1",
            (machine,),
        ).fetchone()
    if not row:
        return None
    return datetime.fromtimestamp(row[0]), dict(zip(METRICS, row[1:]))


def rows_since(db_path, machine, since_ts, limit=50000):
    """Readings after `since_ts` as [[ts, {metric: value}], ...], oldest first.

    Capped by `limit` so a long backlog is collected over several rounds
    rather than in one oversized transfer. Blank metrics are left out of each
    dict, which keeps a transfer small when most sensors are absent.
    """
    cols = ",".join(METRICS)
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT ts,{cols} FROM readings WHERE machine=? AND ts>? "
            f"ORDER BY ts LIMIT ?",
            (machine, int(since_ts), int(limit)),
        ).fetchall()

    out = []
    for row in rows:
        vals = {m: v for m, v in zip(METRICS, row[1:]) if v is not None}
        out.append([row[0], vals])
    return out


def machines(db_path):
    with _connect(db_path) as conn:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT machine FROM readings ORDER BY machine"
        )]


# ── Maintenance ────────────────────────────────────────────────────────────────
def compact(db_path, now=None):
    """Average anything older than FULL_RES_DAYS into 5-minute buckets.

    Only the window between the last run and the current cutoff is touched.
    Roughly a day's worth of rows crosses the 7-day line between launches, so
    without that watermark every start would rewrite the entire history.

    The cutoff is floored to a bucket boundary, which keeps buckets whole:
    a bucket is never half-compacted on one run and half on the next.

    Returns rows removed.
    """
    now    = now or datetime.now()
    raw    = int((now - timedelta(days=FULL_RES_DAYS)).timestamp())
    cutoff = (raw // BUCKET_SECONDS) * BUCKET_SECONDS
    avgs   = ",".join(f"AVG({m})" for m in METRICS)

    start = int(get_meta(db_path, "compacted_through", 0) or 0)
    if cutoff <= start:
        return 0

    with _connect(db_path) as conn:
        before = conn.execute(
            "SELECT COUNT(*) FROM readings WHERE ts>=? AND ts<?", (start, cutoff)
        ).fetchone()[0]
        if not before:
            set_meta(db_path, "compacted_through", cutoff)
            return 0

        bucketed = conn.execute(
            f"SELECT machine,(ts/{BUCKET_SECONDS})*{BUCKET_SECONDS} AS b,{avgs} "
            f"FROM readings WHERE ts>=? AND ts<? GROUP BY machine,b",
            (start, cutoff),
        ).fetchall()

        conn.execute("DELETE FROM readings WHERE ts>=? AND ts<?", (start, cutoff))
        conn.executemany(_upsert_sql(), [list(r) for r in bucketed])

    set_meta(db_path, "compacted_through", cutoff)
    return before - len(bucketed)


def vacuum(db_path):
    """Reclaim freed pages. VACUUM cannot run inside a transaction, so this
    needs its own autocommit connection rather than the usual `with` block."""
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        conn.execute("VACUUM")
    finally:
        conn.close()


# ── One-time CSV import ────────────────────────────────────────────────────────
def import_csv_dir(db_path, csv_dir, machine):
    """Import every AmbientCore_*.csv in a folder.

    Idempotent — importing the same files twice changes nothing, because rows
    upsert on (machine, timestamp).
    """
    if not os.path.isdir(csv_dir):
        return 0, 0

    files = sorted(
        f for f in os.listdir(csv_dir)
        if f.startswith("AmbientCore_") and f.endswith(".csv")
    )
    total = 0
    for name in files:
        rows = []
        try:
            with open(os.path.join(csv_dir, name), newline="") as f:
                for row in csv.DictReader(f):
                    stamp = (row.get("timestamp") or "").strip()
                    if not stamp:
                        continue
                    try:
                        # CSV timestamps are naive local time, as written.
                        ts = int(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").timestamp())
                    except ValueError:
                        continue
                    vals = {}
                    for m in METRICS:
                        raw = (row.get(m) or "").strip()
                        if raw:
                            try:
                                vals[m] = float(raw)
                            except ValueError:
                                pass
                    rows.append((ts, vals))
        except Exception:
            continue
        total += record_many(db_path, machine, rows)

    return len(files), total
