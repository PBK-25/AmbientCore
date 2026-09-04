# AmbientCore agent — server setup

Installs the recording agent on a Linux machine so it keeps its own history
whether or not the workstation is running.

The agent reads `/proc` and `/sys` only. No pip packages, no virtualenv, no
root. Ubuntu's externally-managed-environment restriction never comes up.

Applies to `local-srv-air` and `local-srv-desk`.

## Current deployment (as of 2026-08-18)

| Machine | Tailscale IP | Agent | Linger | Notes |
|---|---|---|---|---|
| `local-srv-air` | 100.126.46.101 | installed, active | enabled | Ubuntu 24.04, 4 cores / 4 GB |
| `local-srv-desk` | 100.100.26.19 | installed, active | enabled | Ubuntu 24.04, 8 cores / 16 GB; powered off since 2026-08-17 |

Use the IP rather than the short name if MagicDNS is not resolving on the
machine you are working from — `sync.py` uses IPs for exactly that reason.

`local-srv-desk` is off, not broken. Its agent recorded until it was shut
down, and the workstation's watermark still points at that moment, so the
whole gap is collected when it comes back.

---

## 1. Copy the files

From the workstation, for each server:

```bash
scp storage.py agent.py kadmin@local-srv-air:~/ambientcore/
```

If the directory does not exist yet:

```bash
ssh kadmin@local-srv-air 'mkdir -p ~/ambientcore'
```

## 2. Check it reads correctly

```bash
ssh kadmin@local-srv-air 'cd ~/ambientcore && python3 agent.py --once'
```

Expect CPU usage, CPU temperature, RAM, disk and uptime. A `None` means that
sensor is unavailable on that machine and is recorded as blank, not zero.

## 3. Install the service

Run **on the server**. This is a user service, so it needs no root:

```bash
mkdir -p ~/.config/systemd/user
cat > ~/.config/systemd/user/ambientcore-agent.service <<'EOF'
[Unit]
Description=AmbientCore metrics agent
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/ambientcore
ExecStart=/usr/bin/python3 %h/ambientcore/agent.py
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now ambientcore-agent
```

## 4. Keep it running when you are logged out

A user service normally stops when the last session ends. This keeps it
running on a headless box:

```bash
sudo loginctl enable-linger kadmin
```

This is the one step that needs `sudo`.

## 5. Confirm

```bash
systemctl --user status ambientcore-agent --no-pager
```

After a minute or so, check readings are accumulating:

```bash
cd ~/ambientcore && python3 agent.py --export-since 0 | head -c 400
```

---

## Removing it

```bash
systemctl --user disable --now ambientcore-agent
rm ~/.config/systemd/user/ambientcore-agent.service
systemctl --user daemon-reload
```

The recorded history stays at `~/.local/share/ambientcore/ambientcore.db`
until deleted by hand.

---

## How collection works

The workstation reaches each server over Tailscale SSH and asks for
everything recorded since the last successful round. Nothing is exposed to
the network by the server, and no inbound firewall rule is needed on the
workstation.

Collection is read-only on the server. The workstation only advances its
marker after rows are stored, so an interrupted round is retried rather than
skipped — a server that was unreachable for days backfills in full on the
next successful round. Rows are keyed on machine plus timestamp and written
as upserts, so collecting the same window twice cannot duplicate a reading.
