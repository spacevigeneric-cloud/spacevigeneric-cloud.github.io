# GO platform email (Raspberry Pi)

On weekdays at 3:55 PM (America/Toronto) this script finds the **Lakeshore East trains leaving
Union Station between 4:00 and 4:15 PM**. It sends one email whose subject starts with
`[Pi platform]`, listing each train's departure time, platform (or "not posted yet") and status.

* **Data source.** The script uses the Metrolinx Open Data API
  (`ServiceUpdate/UnionDepartures/All`) when `GO_API_KEY` is set. Otherwise it opens
  <https://www.gotracker.ca/gotracker/mobile/UnionDeparture/LE/DA> in headless Chromium.
  That page's app fetches its departures as JSON (`…/proxy/web/Messages/DeparturesWithCoachCount/…`).
  The script reads that response, and if it can't, it reads the rendered rows instead
  (`li.departure-row`, cells `[aria-describedby="Scheduled|Pltfrm|Info"]`). Both paths were
  checked against the live page on 2026-11-30.
* **No guessing.** A platform is reported only when GO shows one. `-` or blank becomes
  "not posted yet".
* **Polite.** Each check is one page load (about 4 small requests, with images, fonts and
  analytics blocked), and the browser is closed between checks. There are at most 4 checks,
  3 minutes apart (3:55, 3:58, 4:01, 4:04), and the script stops early once every train has
  a platform. GO usually posts a platform about 10–15 minutes before departure.

## Install (Raspberry Pi OS Bookworm, 64-bit)

```bash
mkdir -p ~/go-platform && cd ~/go-platform
# copy go_platform.py, go-platform.env.example, go-platform.service, go-platform.timer here
python3 -m venv .venv
.venv/bin/pip install playwright
.venv/bin/playwright install chromium
sudo .venv/bin/playwright install-deps chromium

mkdir -p ~/.config
cp go-platform.env.example ~/.config/go-platform.env
chmod 600 ~/.config/go-platform.env
nano ~/.config/go-platform.env      # set MAIL_TO and the same mail method your [Pi status] script uses
```

On **32-bit** Pi OS, Playwright has no bundled browser. Run `sudo apt install chromium`
instead of the two `playwright install` lines, and set `CHROMIUM_PATH=/usr/bin/chromium`.

### Test

```bash
cd ~/go-platform
# Print the email instead of sending it. Pick a window that's still on the board:
.venv/bin/python go_platform.py --dry-run --force --start 18:00 --end 19:00 --attempts 1
# Send a real email once:
.venv/bin/python go_platform.py --force --start 18:00 --end 19:00 --attempts 1
```

### Schedule: systemd timer (recommended; the time zone is explicit)

Edit `User=` and the paths in `go-platform.service` if your user isn't `pi`. Then run:

```bash
sudo cp go-platform.service go-platform.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now go-platform.timer
systemctl list-timers go-platform.timer      # next run: weekday 15:55 Toronto
journalctl -u go-platform.service            # logs
```

### Or schedule with cron

This assumes the Pi's clock is on Toronto time. Check with `timedatectl`, or set it with
`sudo timedatectl set-timezone America/Toronto`. Add this line with `crontab -e`:

```
55 15 * * 1-5 /home/pi/go-platform/.venv/bin/python /home/pi/go-platform/go_platform.py >> /home/pi/go-platform/go-platform.log 2>&1
```

## Options

The config file is `~/.config/go-platform.env`. Command-line flags override it.

| Setting | Default | Flag |
|---|---|---|
| `WINDOW_START` / `WINDOW_END` | `16:00` / `16:15` | `--start` / `--end` |
| `MAX_ATTEMPTS` | `4` | `--attempts` |
| `RETRY_SECONDS` | `180` | `--interval` |
| `MAIL_MODE` | `sendmail` (`smtp`, `command`, `print`) | `--dry-run` prints instead |

The script skips weekends unless you pass `--force`. Holidays aren't skipped. On a holiday
the email just reports whatever GO lists for that window.
