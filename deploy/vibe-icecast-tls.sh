#!/bin/bash
# Run on support.wees.uk as root: give WEESvibe's Icecast a TLS source port (8443) using Caddy's
# Let's Encrypt certificate for vibe-live.wees.uk, kept fresh when Caddy renews it.
set -euo pipefail
CERTDIR=$(dirname "$(ls /var/lib/caddy/.local/share/caddy/certificates/*/vibe-live.wees.uk/vibe-live.wees.uk.crt | head -1)")

cat > /usr/local/sbin/vibe-icecast-cert <<SCRIPT
#!/bin/bash
# Copy Caddy's vibe-live.wees.uk certificate for Icecast; restart Icecast only if it changed.
set -e
NEW=\$(mktemp)
cat "$CERTDIR/vibe-live.wees.uk.crt" "$CERTDIR/vibe-live.wees.uk.key" > "\$NEW"
if ! cmp -s "\$NEW" /etc/icecast2/vibe-live.pem; then
  install -m 640 -o root -g icecast "\$NEW" /etc/icecast2/vibe-live.pem
  systemctl try-restart vibe-icecast.service
  echo "vibe-live certificate updated for Icecast"
fi
rm -f "\$NEW"
SCRIPT
chmod 755 /usr/local/sbin/vibe-icecast-cert

cat > /etc/systemd/system/vibe-icecast-cert.service <<UNIT
[Unit]
Description=Copy the vibe-live.wees.uk certificate for Icecast
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/vibe-icecast-cert
UNIT
cat > /etc/systemd/system/vibe-icecast-cert.path <<UNIT
[Unit]
Description=Watch Caddy's vibe-live.wees.uk certificate
[Path]
PathChanged=$CERTDIR/vibe-live.wees.uk.crt
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/vibe-icecast-cert.timer <<UNIT
[Unit]
Description=Daily check of the vibe-live.wees.uk certificate for Icecast
[Timer]
OnCalendar=daily
Persistent=true
[Install]
WantedBy=timers.target
UNIT

# Empty web root: no public status pages (they would list the live mounts).
mkdir -p /usr/share/icecast2/vibe-empty

python3 - <<'PY'
p = "/etc/icecast2/icecast.xml"
t = open(p).read()
if "<port>8443</port>" not in t:
    t = t.replace("""    <http-headers>""", """    <listen-socket>
        <!-- Venue players push here over TLS (Caddy can't proxy a streaming upload). -->
        <port>8443</port>
        <bind-address>0.0.0.0</bind-address>
        <ssl>1</ssl>
    </listen-socket>
    <http-headers>""", 1)
    t = t.replace("<webroot>/usr/share/icecast2/web</webroot>", "<webroot>/usr/share/icecast2/vibe-empty</webroot>")
    t = t.replace("<adminroot>/usr/share/icecast2/admin</adminroot>",
                  "<adminroot>/usr/share/icecast2/admin</adminroot>\n        <ssl-certificate>/etc/icecast2/vibe-live.pem</ssl-certificate>")
    open(p, "w").write(t)
    print("icecast.xml: TLS port 8443 added, status pages off")
PY

systemctl daemon-reload
/usr/local/sbin/vibe-icecast-cert || true
systemctl enable --now vibe-icecast-cert.path vibe-icecast-cert.timer >/dev/null 2>&1
systemctl restart vibe-icecast.service
sleep 2
systemctl is-active vibe-icecast.service
ss -lntp | grep -E ":(8001|8443) "
