#!/usr/bin/env bash
# Install the GO platform alerts on a Raspberry Pi (Raspberry Pi OS Bookworm or later).
#
#   git clone -b claude/go-transit-platform-scraper-en0c4y \
#     https://github.com/spacevigeneric-cloud/spacevigeneric-cloud.github.io.git go-src
#   cd go-src/pi/go-platform && ./install.sh
#
# Safe to re-run: it keeps an existing ~/.config/go-platform.env.
# Options:  --with-browser   also install Playwright + Chromium (only needed for the fallback)
#           --no-timer       don't install/enable the systemd timer
set -euo pipefail

WITH_BROWSER=0; TIMER=1
for a in "$@"; do
  case "$a" in
    --with-browser) WITH_BROWSER=1 ;;
    --no-timer) TIMER=0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user (it uses sudo only where needed)." >&2; exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/go-platform"
CONF="$HOME/.config/go-platform.env"
ME="$(id -un)"

echo "==> Installing to $DEST for user $ME"
command -v python3 >/dev/null || { sudo apt-get update && sudo apt-get install -y python3; }
python3 -c 'import venv' 2>/dev/null || sudo apt-get install -y python3-venv
python3 - <<'EOF' || { echo "Python 3.9+ is required (for zoneinfo)." >&2; exit 1; }
import sys, zoneinfo; zoneinfo.ZoneInfo("America/Toronto"); assert sys.version_info >= (3, 9)
EOF

mkdir -p "$DEST" "$HOME/.config"
install -m 0755 "$SRC/go_platform.py" "$DEST/go_platform.py"
install -m 0644 "$SRC/go-platform.env.example" "$SRC/README.md" "$DEST/"
[ -d "$DEST/.venv" ] || python3 -m venv "$DEST/.venv"

if [ "$WITH_BROWSER" = 1 ]; then
  echo "==> Installing Playwright + Chromium (fallback only)"
  "$DEST/.venv/bin/pip" install -q --upgrade pip playwright
  if [ "$(uname -m)" = "aarch64" ] || [ "$(uname -m)" = "x86_64" ]; then
    "$DEST/.venv/bin/playwright" install chromium
    sudo "$DEST/.venv/bin/playwright" install-deps chromium
  else
    echo "    32-bit OS: using the system Chromium instead"
    sudo apt-get install -y chromium || sudo apt-get install -y chromium-browser
  fi
fi

if [ ! -f "$CONF" ]; then
  echo "==> Creating $CONF"
  TOPIC="go-$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  sed "s|^NTFY_TOPIC=.*|NTFY_TOPIC=$TOPIC|" "$SRC/go-platform.env.example" > "$CONF"
  if [ "$WITH_BROWSER" = 1 ] && [ "$(uname -m)" != "aarch64" ] && [ "$(uname -m)" != "x86_64" ]; then
    CHROME="$(command -v chromium || command -v chromium-browser || true)"
    [ -n "$CHROME" ] && echo "CHROMIUM_PATH=$CHROME" >> "$CONF"
  fi
  chmod 600 "$CONF"
  NEW_TOPIC=1
else
  echo "==> Keeping existing $CONF"
  NEW_TOPIC=0
fi
TOPIC="$(sed -n 's/^NTFY_TOPIC=//p' "$CONF" | head -1)"

if [ "$TIMER" = 1 ]; then
  if ! command -v systemctl >/dev/null || [ ! -d /run/systemd/system ]; then
    echo "systemd not running; skipping the timer (use the cron line in README.md)." >&2
  else
    echo "==> Installing systemd timer (weekdays 15:45 America/Toronto)"
    tmp="$(mktemp -d)"
    sed -e "s|^User=.*|User=$ME|" \
        -e "s|^WorkingDirectory=.*|WorkingDirectory=$DEST|" \
        -e "s|^ExecStart=.*|ExecStart=$DEST/.venv/bin/python $DEST/go_platform.py --config $CONF|" \
        "$SRC/go-platform.service" > "$tmp/go-platform.service"
    sudo install -m 0644 "$tmp/go-platform.service" "$SRC/go-platform.timer" /etc/systemd/system/
    rm -rf "$tmp"
    sudo systemctl daemon-reload
    sudo systemctl enable --now go-platform.timer
    systemctl list-timers go-platform.timer --no-pager || true
  fi
fi

echo
echo "==> Checking GO Tracker is reachable"
if "$DEST/.venv/bin/python" - "$DEST" <<'EOF'
import sys; sys.path.insert(0, sys.argv[1])
import go_platform as g
from datetime import datetime
rows = g.board_direct(datetime.now(g.TZ))
print(f"    OK: {len(rows)} Lakeshore East departures on the Union board right now")
EOF
then :; else echo "    Could not read the GO board (network?). The routine will retry at run time."; fi

echo
echo "==> Sending a test notification"
"$DEST/.venv/bin/python" "$DEST/go_platform.py" --config "$CONF" --test-notify || true

cat <<EOF

Done.
  Phone: install the "ntfy" app, tap +, and subscribe to this topic:

      $TOPIC

  Then re-send the test with:
      $DEST/.venv/bin/python $DEST/go_platform.py --test-notify
  Settings:  $CONF
  Logs:      journalctl -u go-platform.service
EOF
[ "$NEW_TOPIC" = 1 ] && echo "  (The topic name is your only password. Keep it private.)"
exit 0
