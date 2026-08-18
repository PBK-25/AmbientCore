"""
AmbientCore — Telegram notifications.

Sends a daily snapshot of the whole fleet, and a warning the moment something
needs attention: the room sensor's battery running down, the sensor dropping
off, a machine going quiet, or a reading crossing a critical threshold.

The bot token is read from telegram.env next to the database, never from the
repository. Only urllib is used, so the frozen build needs no extra packages.

Alerts are edge-triggered: each condition notifies once when it starts and
once when it clears, with the state kept in the database so a restart does
not repeat a warning that was already sent.
"""

import os
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime

import storage

API_BASE    = "https://api.telegram.org"
TIMEOUT     = 15
TOKEN_KEY   = "TELEGRAM_BOT_TOKEN"
CHAT_ID_KEY = "TELEGRAM_CHAT_ID"


# ── Credentials ────────────────────────────────────────────────────────────────
def token_path(data_dir):
    return os.path.join(data_dir, "telegram.env")


def _read_env(data_dir, wanted):
    try:
        with open(token_path(data_dir)) as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and key.strip() == wanted:
                    return value.strip() or None
    except Exception:
        pass
    return os.environ.get(wanted) or None


def load_token(data_dir):
    """Read the bot token, or None when not configured.

    Kept out of config.json deliberately, so neither a commit nor a config
    dump can leak it.
    """
    return _read_env(data_dir, TOKEN_KEY)


def load_chat_id(data_dir, cfg=None):
    """Destination chat, from telegram.env first, then config.

    Keeping both halves of the credentials in one file means setting Telegram
    up is a single file to create, rather than a file plus a config edit that
    can be half-done.
    """
    return _read_env(data_dir, CHAT_ID_KEY) or (cfg or {}).get("telegram_chat_id") or None


def configured(data_dir, cfg):
    return bool(load_token(data_dir)) and bool(load_chat_id(data_dir, cfg))


# ── Sending ────────────────────────────────────────────────────────────────────
def send(data_dir, cfg, text):
    """Post one message. Returns True on success.

    Plain text with no parse mode: an underscore in a machine name should
    never be able to cost us a warning.
    """
    token   = load_token(data_dir)
    chat_id = load_chat_id(data_dir, cfg)
    if not token or not chat_id:
        return False

    payload = urllib.parse.urlencode({
        "chat_id": str(chat_id),
        "text": text[:4000],
        "disable_web_page_preview": "true",
    }).encode()

    req = urllib.request.Request(API_BASE + "/bot" + token + "/sendMessage",
                                 data=payload)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode()).get("ok", False)


# ── Formatting ─────────────────────────────────────────────────────────────────
def _age(seconds):
    if seconds < 60:
        return str(int(seconds)) + "s"
    if seconds < 3600:
        return str(int(seconds // 60)) + "m"
    if seconds < 86400:
        return str(int(seconds // 3600)) + "h"
    return str(int(seconds // 86400)) + "d"


def _uptime(seconds):
    if seconds is None:
        return "?"
    days, rem = divmod(int(seconds), 86400)
    hours = rem // 3600
    if days:
        return str(days) + "d " + str(hours) + "h"
    return str(hours) + "h " + str((rem % 3600) // 60) + "m"


def _val(value, suffix, decimals=1):
    if value is None:
        return "--"
    return format(value, "." + str(decimals) + "f") + suffix


# ── Battery ────────────────────────────────────────────────────────────────────
def battery_level(db_path, machine, minutes=30):
    """Smoothed battery voltage, or None.

    A single sample is unreliable: the cell sags while the sensor transmits,
    and readings swung by several hundred millivolts within one day while the
    last battery was dying. The median over a window drives the alert instead,
    so a momentary dip cannot trigger one.
    """
    try:
        series = storage.history(db_path, "room_batt_mv",
                                 hours=max(minutes / 60.0, 0.1), machine=machine)
    except Exception:
        return None
    values = sorted(v for _, v in series if v is not None)
    if not values:
        return None
    return values[len(values) // 2]


def _last_reading_ts(db_path, metric, machine):
    try:
        series = storage.history(db_path, metric, hours=48, machine=machine)
    except Exception:
        return None
    return series[-1][0].timestamp() if series else None


# ── Conditions ─────────────────────────────────────────────────────────────────
def evaluate(db_path, cfg, machines, local_machine, now=None):
    """Which alert conditions hold right now.

    Returns {key: (active, message)}. The caller decides which are new.
    """
    now     = now or time.time()
    results = {}

    batt_warn   = cfg.get("batt_warn_mv", 2800)
    batt_crit   = cfg.get("batt_critical_mv", 2500)
    sensor_gap  = cfg.get("sensor_offline_minutes", 15) * 60
    machine_gap = cfg.get("machine_offline_minutes", 30) * 60

    # Room sensor battery. Thresholds come from watching the last cell die:
    # it sat near 2850 mV for weeks, began falling at 2800, and was flat
    # eleven days later.
    level = battery_level(db_path, local_machine)
    results["batt_critical"] = (
        level is not None and level <= batt_crit,
        "Room sensor battery CRITICAL: " + format(level or 0, ".0f") + " mV. "
        "Replace it now — the last cell lasted about four days from here.",
    )
    results["batt_warn"] = (
        level is not None and batt_crit < level <= batt_warn,
        "Room sensor battery low: " + format(level or 0, ".0f") + " mV. "
        "The last cell ran about eleven days from this point.",
    )

    # A flat battery looks exactly like the sensor going quiet.
    last_room = _last_reading_ts(db_path, "room_temp", local_machine)
    results["sensor_offline"] = (
        last_room is None or (now - last_room) > sensor_gap,
        "Room sensor is not reporting"
        + ((" (last reading " + _age(now - last_room) + " ago)") if last_room
           else " (no readings at all)")
        + ". A flat battery looks exactly like this.",
    )

    # Room temperature at or past the critical threshold.
    try:
        latest = storage.latest(db_path, local_machine)
    except Exception:
        latest = None
    room_now  = latest[1].get("room_temp") if latest else None
    room_crit = cfg.get("room_critical")
    results["room_critical"] = (
        room_now is not None and room_crit is not None and room_now >= room_crit,
        "Room temperature " + _val(room_now, "C") + " is at or above the "
        "critical threshold of " + _val(room_crit, "C", 0),
    )

    # Machines that have gone quiet.
    for machine in machines:
        if machine == local_machine:
            continue
        try:
            seen = storage.latest(db_path, machine)
        except Exception:
            seen = None
        if seen is None:
            results["offline:" + machine] = (False, "")
            continue
        age = now - seen[0].timestamp()
        results["offline:" + machine] = (
            age > machine_gap,
            machine + " has not reported for " + _age(age),
        )

    return results


# ── State, so a condition notifies once ────────────────────────────────────────
def _state_key(key):
    return "alert:" + key


def fire(db_path, data_dir, cfg, results, send_fn=None, on_error=None):
    """Send messages for conditions that just started or just cleared.

    Returns the list of messages sent. State lives in the database and only
    advances once a message is away, so a failed send is retried next round
    rather than lost. Failures go to `on_error` rather than being swallowed:
    a notifier that has quietly stopped delivering is the one fault that
    would otherwise never announce itself.
    """
    sender = send_fn or (lambda text: send(data_dir, cfg, text))
    sent   = []

    for key, (active, message) in sorted(results.items()):
        was = storage.get_meta(db_path, _state_key(key)) == "1"
        if active == was:
            continue
        text = ("WARNING\n" + message) if active else ("Resolved\n" + _cleared(key))
        try:
            if sender(text):
                sent.append(text)
                storage.set_meta(db_path, _state_key(key), "1" if active else "0")
            elif on_error:
                on_error(key, "send returned false")
        except Exception as exc:
            if on_error:
                on_error(key, repr(exc))
    return sent


def _cleared(key):
    if key.startswith("offline:"):
        return key.split(":", 1)[1] + " is reporting again"
    return {
        "batt_critical":  "Room sensor battery is back above the critical level",
        "batt_warn":      "Room sensor battery is back above the warning level",
        "sensor_offline": "Room sensor is reporting again",
        "room_critical":  "Room temperature is back below the critical threshold",
    }.get(key, key + " is back to normal")


# ── Daily snapshot ─────────────────────────────────────────────────────────────
def snapshot(db_path, cfg, machines, local_machine, now=None):
    now   = now or time.time()
    lines = ["AmbientCore daily snapshot - "
             + datetime.now().strftime("%Y-%m-%d %H:%M"), ""]

    for machine in machines:
        try:
            latest = storage.latest(db_path, machine)
        except Exception:
            latest = None

        if latest is None:
            lines += [machine, "  no readings", ""]
            continue

        seen_at, v = latest
        age   = now - seen_at.timestamp()
        state = "live" if age <= 300 else ("last seen " + _age(age) + " ago")
        lines.append(machine + "  (" + state + ")")
        lines.append("  CPU " + _val(v.get("cpu_usage"), "%", 0)
                     + "   temp " + _val(v.get("cpu_temp"), "C", 0))
        lines.append("  RAM " + _val(v.get("ram_usage"), "%", 0)
                     + "   disk " + _val(v.get("disk_usage"), "%", 0))
        lines.append("  uptime " + _uptime(v.get("uptime_s")))
        if v.get("gpu_temp") is not None:
            lines.append("  GPU " + _val(v.get("gpu_temp"), "C", 0)
                         + "   " + _val(v.get("gpu_usage"), "%", 0))
        if v.get("room_temp") is not None:
            lines.append("  room " + _val(v.get("room_temp"), "C")
                         + "   humidity " + _val(v.get("room_hum"), "%", 0))
        lines.append("")

    level = battery_level(db_path, local_machine)
    if level is not None:
        warn = cfg.get("batt_warn_mv", 2800)
        lines.append("Room sensor battery: " + format(level, ".0f") + " mV ("
                     + ("OK" if level > warn else "LOW - replace soon") + ")")

    try:
        series = storage.history(db_path, "room_temp", hours=24,
                                 machine=local_machine)
    except Exception:
        series = []
    if series:
        temps = [v for _, v in series]
        lines.append("Room over 24h: min " + format(min(temps), ".1f")
                     + "C  max " + format(max(temps), ".1f")
                     + "C  now " + format(temps[-1], ".1f") + "C")

    return "\n".join(lines).strip()


def due_today(db_path, cfg, now=None):
    """True when today's snapshot has not been sent and the hour has arrived."""
    now  = now or datetime.now()
    hour = cfg.get("daily_report_hour", 8)
    if now.hour < hour:
        return False
    return storage.get_meta(db_path, "daily_snapshot_sent") != now.strftime("%Y-%m-%d")


def mark_sent(db_path, now=None):
    now = now or datetime.now()
    storage.set_meta(db_path, "daily_snapshot_sent", now.strftime("%Y-%m-%d"))
