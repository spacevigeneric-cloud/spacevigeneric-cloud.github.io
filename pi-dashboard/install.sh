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

if [ ! -f /etc/pi-dashboard.env ]; then
  TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  cat > /etc/pi-dashboard.env <<CONF
DASH_PORT=8080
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

PORT=$(grep -E '^DASH_PORT=' /etc/pi-dashboard.env | cut -d= -f2)
echo
echo "Dashboard: http://$(hostname -I | awk '{print $1}'):${PORT:-8080}"
echo "Event token: $(grep -E '^DASH_TOKEN=' /etc/pi-dashboard.env | cut -d= -f2)"
echo "(token is stored in /etc/pi-dashboard.env)"
