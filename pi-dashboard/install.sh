#!/usr/bin/env bash
# Installs the dashboard as a systemd service. Run on the Pi: sudo ./install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo ./install.sh"; exit 1; }
cd "$(dirname "$0")"

id pidash >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin pidash
getent group video >/dev/null && usermod -aG video pidash   # lets vcgencmd read throttling/voltage

install -d /opt/pi-dashboard/static
install -m 644 server.py /opt/pi-dashboard/server.py
install -m 644 static/* /opt/pi-dashboard/static/

# Use the standard web port 80 (address without ":8080") unless something else already has it.
port_free() {
  python3 -c 'import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", int(sys.argv[1])))' "$1" 2>/dev/null
}
if [ ! -f /etc/pi-dashboard.env ]; then
  if port_free 80; then PORT=80; else PORT=8080; echo "Port 80 is in use, using 8080."; fi
  TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  cat > /etc/pi-dashboard.env <<CONF
DASH_PORT=$PORT
DASH_TOKEN=$TOKEN
# Ignore repeat events of the same type within this many seconds
DASH_DEBOUNCE=60
CONF
  chmod 640 /etc/pi-dashboard.env
  chgrp pidash /etc/pi-dashboard.env
fi

install -m 644 deploy/pi-dashboard.service /etc/systemd/system/pi-dashboard.service
systemctl daemon-reload
systemctl enable --now pi-dashboard
systemctl restart pi-dashboard

# Lets other devices find the Pi as <hostname>.local (preinstalled on Raspberry Pi OS)
systemctl is-active --quiet avahi-daemon || { apt-get install -y avahi-daemon >/dev/null 2>&1 && systemctl enable --now avahi-daemon; } || true

PORT=$(grep -E '^DASH_PORT=' /etc/pi-dashboard.env | cut -d= -f2)
SUFFIX=""; [ "${PORT:-80}" = "80" ] || SUFFIX=":$PORT"
sleep 1
systemctl is-active --quiet pi-dashboard || { echo "The dashboard didn't start. See: sudo journalctl -u pi-dashboard -n 30"; exit 1; }
echo
echo "Dashboard is running. Open it from any device on your Wi-Fi:"
echo "  http://$(hostname).local$SUFFIX"
echo "  http://$(hostname -I | awk '{print $1}')$SUFFIX"
echo "Event token: $(grep -E '^DASH_TOKEN=' /etc/pi-dashboard.env | cut -d= -f2)"
echo "(token is stored in /etc/pi-dashboard.env)"
