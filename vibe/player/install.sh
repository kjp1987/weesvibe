#!/bin/bash
# WEESvibe Player installer — Raspberry Pi OS Lite (64-bit, Bookworm or newer), run as root.
#   curl -fsSL "https://<wss>/api/vibe/install.sh?token=<token>" | sudo bash [-s -- --audio=dacpro]
# Audio: dacpro (Raspberry Pi DAC Pro, default) | dacplus | hifiberry-xlr | hifiberry-dacplus | usb | hdmi
set -euo pipefail
SERVER="__SERVER__"
TOKEN="__TOKEN__"
AUDIO="dacpro"
for a in "$@"; do case "$a" in --audio=*) AUDIO="${a#--audio=}";; esac; done

[ "$(id -u)" = 0 ] || { echo "Run with sudo."; exit 1; }
echo "== WEESvibe Player: installing (audio: $AUDIO)"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq mpv python3 tzdata ca-certificates curl alsa-utils ffmpeg grim cage fonts-dejavu-core >/dev/null
# Chromium for the screens (package name differs between Raspberry Pi OS releases).
apt-get install -y -qq chromium-browser >/dev/null 2>&1 || apt-get install -y -qq chromium >/dev/null
CHROMIUM=$(command -v chromium-browser || command -v chromium)

id weesvibe >/dev/null 2>&1 || useradd --system --home /var/lib/weesvibe --shell /usr/sbin/nologin weesvibe
usermod -aG audio,video,render,input weesvibe
install -d -o weesvibe -g weesvibe /var/lib/weesvibe /opt/weesvibe
install -d -m 750 -o root -g weesvibe /etc/weesvibe
cat > /etc/weesvibe/player.json <<EOF
{"server": "$SERVER", "token": "$TOKEN", "audio": "$AUDIO", "audio_device": "alsa/vibeout"}
EOF
chmod 640 /etc/weesvibe/player.json; chgrp weesvibe /etc/weesvibe/player.json

curl -fsSL -H "Authorization: Bearer $TOKEN" "$SERVER/api/vibe/player/agent" -o /opt/weesvibe/weesvibe-player.py
python3 -m py_compile /opt/weesvibe/weesvibe-player.py
chown weesvibe:weesvibe /opt/weesvibe/weesvibe-player.py

# Sound card overlay + RTC battery charging (Pi 5) in the firmware config.
CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
REBOOT=0
add_line() { grep -qxF "$1" "$CFG" || { printf "\n[all]\n%s\n" "$1" >> "$CFG"; REBOOT=1; }; }
case "$AUDIO" in
  dacpro)            add_line "dtoverlay=rpi-dacpro" ;;
  dacplus)           add_line "dtoverlay=rpi-dacplus" ;;
  hifiberry-xlr)     add_line "dtoverlay=hifiberry-dacplus-pro" ;;
  hifiberry-dacplus) add_line "dtoverlay=hifiberry-dacplus" ;;
esac
if grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null; then add_line "dtparam=rtc_bbat_vchg=3000000"; fi

# Audio loopback so "Listen in" can stream exactly what the venue hears.
echo snd-aloop > /etc/modules-load.d/weesvibe.conf
modprobe snd-aloop 2>/dev/null || true

# At every boot, point the "vibeout" ALSA device at the sound card (+ the loopback copy for listen-in).
cat > /opt/weesvibe/audio-setup.sh <<'AUDIOSETUP'
#!/bin/bash
AUDIO=$(python3 -c 'import json;print(json.load(open("/etc/weesvibe/player.json")).get("audio","dacpro"))')
case "$AUDIO" in
  dacpro|dacplus) PAT='DAC|IQaudIO' ;;
  hifiberry*)     PAT='[Hh]i[Ff]i[Bb]erry' ;;
  usb)            PAT='USB' ;;
  hdmi)           PAT='vc4hdmi0|HDMI' ;;
  *)              PAT='DAC' ;;
esac
CARD=$(grep -E "$PAT" /proc/asound/cards | grep -v Loopback | head -1 | sed -E 's/^ *[0-9]+ \[([^ ]+) *\].*/\1/')
if [ -n "$CARD" ] && [ -e /proc/asound/Loopback ]; then
  cat > /etc/asound.conf <<CONF
pcm.vibeboth { type multi
  slaves.a { pcm "hw:CARD=$CARD,DEV=0" channels 2 }
  slaves.b { pcm "hw:Loopback,0,0" channels 2 }
  bindings.0 { slave a channel 0 } bindings.1 { slave a channel 1 }
  bindings.2 { slave b channel 0 } bindings.3 { slave b channel 1 } }
pcm.viberoute { type route slave.pcm "vibeboth" ttable.0.0 1 ttable.1.1 1 ttable.0.2 1 ttable.1.3 1 }
pcm.vibeout { type plug slave.pcm "viberoute" }
CONF
elif [ -n "$CARD" ]; then
  printf 'pcm.vibeout { type plug slave.pcm "hw:CARD=%s,DEV=0" }\n' "$CARD" > /etc/asound.conf
else
  printf 'pcm.vibeout { type plug slave.pcm "default" }\n' > /etc/asound.conf
fi
# Everything else (the screen browser playing music videos) also goes to the amp + listen-in.
[ -n "$CARD" ] && printf 'pcm.!default vibeout\nctl.!default { type hw card %s }\n' "$CARD" >> /etc/asound.conf
AUDIOSETUP
chmod 755 /opt/weesvibe/audio-setup.sh
cat > /etc/systemd/system/weesvibe-audio.service <<'UNIT'
[Unit]
Description=WEESvibe audio routing (sound card + listen-in loopback)
After=sound.target
Before=weesvibe-player.service
[Service]
Type=oneshot
ExecStart=/opt/weesvibe/audio-setup.sh
[Install]
WantedBy=multi-user.target
UNIT

# The screen: a kiosk browser (cage + Chromium) on HDMI showing the player's local renderer.
cat > /etc/pam.d/weesvibe-screen <<'PAM'
auth     required pam_unix.so nullok
account  required pam_unix.so
session  required pam_unix.so
session  required pam_systemd.so
PAM
cat > /etc/systemd/system/weesvibe-screen.service <<UNIT
[Unit]
Description=WEESvibe Screen (kiosk browser on HDMI)
After=systemd-user-sessions.service weesvibe-player.service
Conflicts=getty@tty1.service

[Service]
User=weesvibe
PAMName=weesvibe-screen
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=yes
StandardInput=tty-fail
UtmpIdentifier=tty1
UtmpMode=user
Environment=XDG_SESSION_TYPE=wayland
ExecStartPre=/bin/sleep 5
ExecStart=/usr/bin/cage -s -- $CHROMIUM --kiosk --noerrdialogs --disable-infobars --no-first-run --incognito --disable-translate --autoplay-policy=no-user-gesture-required --check-for-update-interval=31536000 --ozone-platform=wayland http://127.0.0.1:8090/screen.html
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

# Only the player may reboot the box remotely (Reboot box button).
echo "weesvibe ALL=(root) NOPASSWD: /usr/bin/systemctl reboot" > /etc/sudoers.d/weesvibe
chmod 440 /etc/sudoers.d/weesvibe

# Keep the journal in RAM (saves the SD card) and cap it.
mkdir -p /etc/systemd/journald.conf.d
printf "[Journal]\nStorage=volatile\nRuntimeMaxUse=50M\n" > /etc/systemd/journald.conf.d/weesvibe.conf

cat > /etc/systemd/system/weesvibe-player.service <<'EOF'
[Unit]
Description=WEESvibe Player (background music + screens)
After=network-online.target sound.target
Wants=network-online.target

[Service]
User=weesvibe
Group=weesvibe
SupplementaryGroups=audio video render input
RuntimeDirectory=weesvibe
ExecStart=/usr/bin/python3 /opt/weesvibe/weesvibe-player.py
Restart=always
RestartSec=5
Nice=-5

[Install]
WantedBy=multi-user.target
EOF
# The kiosk screen owns tty1, so the text console must not grab it.
systemctl disable --now getty@tty1.service >/dev/null 2>&1 || true
systemctl daemon-reload
systemctl enable weesvibe-audio.service weesvibe-player.service weesvibe-screen.service >/dev/null

echo "== Sound cards found:"; aplay -l 2>/dev/null | grep -E "^card" || echo "   (none yet — appears after reboot)"
if [ "$REBOOT" = 1 ]; then
  echo "== Sound card enabled — rebooting in 5 s. The player starts by itself afterwards."
  sleep 5; systemctl reboot
else
  systemctl start weesvibe-audio.service
  systemctl restart weesvibe-player.service weesvibe-screen.service
  echo "== WEESvibe Player is running. Check the venue page in WSS — it should show online within a minute."
fi
