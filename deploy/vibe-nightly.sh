#!/bin/bash
# Install WEESvibe's morning job on support.wees.uk: 05:30 UK time — rescan the NAS library,
# refresh due playlists, rebuild new-music picks. Venue boxes download in their window (06:00–10:00).
set -euo pipefail
cat > /etc/systemd/system/vibe-nightly.service <<'UNIT'
[Unit]
Description=WEESvibe morning job: library rescan + playlist refresh + new-music picks
After=network-online.target remote-fs.target
Wants=network-online.target

[Service]
Type=oneshot
User=wees-support
WorkingDirectory=/opt/wees-support
ExecStart=/opt/wees-support/venv/bin/python manage.py vibe_nightly
TimeoutStartSec=3h
Nice=10
IOSchedulingClass=idle
UNIT
cat > /etc/systemd/system/vibe-nightly.timer <<'UNIT'
[Unit]
Description=WEESvibe morning job at 05:30 UK time

[Timer]
OnCalendar=*-*-* 05:30:00 Europe/London
Persistent=true

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now vibe-nightly.timer >/dev/null
systemctl list-timers vibe-nightly.timer --no-pager | head -3
