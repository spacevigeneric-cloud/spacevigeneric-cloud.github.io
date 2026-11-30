# GO platform alerts (Raspberry Pi)

Phone notifications for the **Lakeshore East trains leaving Union Station between 3:55 and
4:15 PM**. They tell you each train's platform as soon as GO posts it, and warn you if delays
mean no train will leave by 4:15.

## What happens each weekday

| Time | What the Pi does |
|---|---|
| 3:45 PM | Reads the Union departures board and finds the Lakeshore East trains scheduled for 3:55–4:15 (normally two). Looks each one up for delays and cancellations. |
| 8 min before each train | GO posts the platform about 8 minutes before departure. The Pi checks once a minute from then on and sends **"4:03 pm GO: Platform 11 & 12"** as soon as it appears. If the train is delayed, it waits for the new expected time. |
| 3 min before, still no platform | Sends "platform not posted yet". It never guesses a platform, and it sends another alert if one posts. |
| Train cancelled | Sends "4:03 pm GO cancelled". |
| No train will leave by 4:15 | Sends one **urgent** alert. It compares arrival at **Woodbine & Mortimer** by the earliest GO option (a delayed train, or the next train after 4:15) and by TTC. **GO wins unless the TTC is more than 10 minutes faster.** The alert also mentions any live TTC disruption on the route. |

The two routes compared:

* **GO:** train to Danforth GO, walk to Main Street station, Line 2 west one stop to Woodbine,
  then north on Woodbine Ave to Mortimer (walk or the 91 Woodbine bus). The last leg is a
  fixed estimate, `GO_LAST_LEG_MIN` (default 25).
* **TTC:** Line 1 north from Union to Bloor-Yonge, Line 2 east to Woodbine, then the same
  Woodbine Ave leg. Door to door is `TTC_MINUTES` (default 50), counted from 3:55 or from when
  the alert fires, whichever is later.

The GO time uses GO's live expected arrival at Danforth. The walk and subway legs are fixed
estimates, not a live trip plan, so tune both numbers to your real times. If TTC's live alerts
show an unplanned disruption on the TTC route, the alert recommends GO. If one affects the
Main Street–Woodbine hop, it suggests walking from Danforth GO instead.

**Data:** the same public JSON the GO Tracker page loads: the Union board
(`…/proxy/web/Messages/DeparturesWithCoachCount/Danforth GO`) and per-trip status
(`…/proxy/web/Schedule/Today/Trip/<n>`). The delay rule is copied from GO Tracker's own code
(`delaySecond > 180`). If the board call fails, the script renders
<https://www.gotracker.ca/gotracker/mobile/UnionDeparture/LE/DA> in headless Chromium instead.
TTC status comes from `alerts.ttc.ca`. A typical day makes about 20 small requests.

## Install (Raspberry Pi OS Bookworm)

Run this on the Pi as your normal user:

```bash
git clone -b claude/go-transit-platform-scraper-en0c4y \
  https://github.com/spacevigeneric-cloud/spacevigeneric-cloud.github.io.git ~/go-src
cd ~/go-src/pi/go-platform && ./install.sh
```

(After the PR is merged, drop the `-b …` part.) `install.sh` does the following:

* copies the script to `~/go-platform` and creates a Python virtual environment;
* creates `~/.config/go-platform.env` (mode 600) with a random ntfy topic, keeping your
  existing file if there is one;
* installs and enables the systemd timer for weekdays at 15:45 America/Toronto, with your
  user and paths filled in;
* checks that the GO board is reachable, sends a test push, and prints the topic to subscribe to.

Add `--with-browser` to also install Playwright and Chromium for the fallback, or
`--no-timer` to skip the timer. You can re-run it any time to update the script.

**On your phone:** install **ntfy** (App Store or Google Play), tap **+**, and subscribe to the
topic the installer printed. The topic name is the only "password", so keep it private.

The script itself uses only the Python standard library.

### Test

```bash
cd ~/go-platform
.venv/bin/python go_platform.py --test-notify                 # one push to your phone
# Dry run on a later train (prints instead of pushing). Pick a window 10-20 min from now:
.venv/bin/python go_platform.py --dry-run --force --start 17:45 --end 17:55
```

### Schedule

`install.sh` sets up the timer. To check on it:

```bash
systemctl list-timers go-platform.timer      # next run: weekday 15:45 Toronto
journalctl -u go-platform.service -f         # watch a run
```

### Or schedule with cron

This assumes the Pi's clock is on Toronto time (check with `timedatectl`). Add this line with
`crontab -e`:

```
45 15 * * 1-5 /home/pi/go-platform/.venv/bin/python /home/pi/go-platform/go_platform.py >> /home/pi/go-platform/go-platform.log 2>&1
```

## Settings

All settings live in `~/.config/go-platform.env`, and every one is described in
`go-platform.env.example`. The main ones are `WINDOW_START`/`WINDOW_END`, `PLATFORM_LEAD_MIN`,
`GO_LAST_LEG_MIN`, `TTC_MINUTES`, `GO_PREFERENCE_MIN`, `READY_AT`, and `NOTIFY` (`ntfy`, `email`, or `ntfy,email`). The script skips
weekends unless you pass `--force`. Holidays aren't skipped.
