# Pi Home Dashboard

A web dashboard for a Raspberry Pi that works on desktop and phone. It shows:

- **Hardware:** CPU (total and per core), temperature, memory and swap, disks, disk I/O, network, Wi-Fi signal, fan speed, core voltage, under-voltage/throttling flags, uptime, plus one-hour charts.
- **Ring → Light:** how many times the Ring camera turned the light on (today, 7 days, 30 days, a per-day chart and the latest events).
- **Litter box → Vacuum:** the same counts for each time the litter box started the vacuum.
- **Updates:** when apt last checked for updates, when updates were last installed, every package that changed (old → new version), what's waiting to install (security updates flagged), and whether a reboot is needed.

It uses only the Python 3 standard library, so there's nothing to `pip install`.

## Install on the Pi

```bash
git clone https://github.com/spacevigeneric-cloud/spacevigeneric-cloud.github.io.git
cd spacevigeneric-cloud.github.io/pi-dashboard
sudo ./install.sh
```

At the end it prints the dashboard address (for example `http://raspberrypi.local`) and an **event token**. Open the address on your phone and use *Add to Home Screen* to get an app-like icon.

To try it without installing: `DASH_TOKEN=test python3 server.py`, then open `http://raspberrypi.local:8080`.
To preview the page with sample data: open `static/index.html?demo`.

Useful commands:

```bash
sudo systemctl status pi-dashboard     # is it running?
sudo journalctl -u pi-dashboard -f     # logs
sudo nano /etc/pi-dashboard.env        # port, token, debounce
sudo systemctl restart pi-dashboard    # apply changes
```

## Recording the Ring and litter-box events

The Pi can't see Ring or the litter box directly. Whatever runs those automations sends the dashboard a small web request each time one fires:

```
POST http://raspberrypi.local/api/events/ring_light
POST http://raspberrypi.local/api/events/litter_vacuum
Header: X-Token: <your token>          (or add ?token=<your token> to the URL)
Body (optional JSON): {"source": "home-assistant", "note": "Front door motion"}
```

Repeat events of the same type within 60 seconds are ignored, so one motion burst counts once. Change `DASH_DEBOUNCE` in `/etc/pi-dashboard.env` (`0` turns this off).

If `raspberrypi.local` does not resolve (some routers and Docker containers), use the Pi's IP address instead, e.g. `http://192.168.1.42`.

Test it from any computer on your network:

```bash
curl -X POST -H "X-Token: YOUR_TOKEN" http://raspberrypi.local/api/events/ring_light
```

### Home Assistant

Add this to `configuration.yaml`, and put `pidash_token: YOUR_TOKEN` in `secrets.yaml`:

```yaml
rest_command:
  pidash_event:
    url: "http://raspberrypi.local/api/events/{{ type }}"
    method: POST
    headers:
      X-Token: !secret pidash_token
    content_type: "application/json"
    payload: '{"source": "home-assistant", "note": "{{ note }}"}'
```

Then add one action to the automation that turns on the light, and one to the automation that starts the vacuum:

```yaml
# in the "Ring motion -> light on" automation
- action: rest_command.pidash_event
  data:
    type: ring_light
    note: "Front door motion"

# in the "Litter box -> vacuum" automation
- action: rest_command.pidash_event
  data:
    type: litter_vacuum
    note: "Litter box cycle"
```

If you don't have an automation to edit (for example the light is switched by an Alexa routine), make a new Home Assistant automation that triggers when the light turns on, or when the vacuum starts cleaning, and calls the same action.

### IFTTT, Node-RED or anything else

Use a webhook or HTTP action with the URL `http://raspberrypi.local/api/events/ring_light?token=YOUR_TOKEN`, method `POST`. Services in the cloud such as IFTTT can't reach a Pi on your home network unless you expose it (for example with Tailscale Funnel or a Cloudflare Tunnel). Running the automation locally in Home Assistant or Node-RED avoids that.

## Updates panel: where the data comes from

| Shown | Source |
|---|---|
| Last checked | `/var/lib/apt/periodic/update-success-stamp`, or the apt package lists |
| What was installed | `/var/log/apt/history.log` and its rotated `.gz` files |
| Waiting to install | `apt list --upgradable` (cached 10 minutes, or press **Re-scan**) |
| Reboot needed | `/var/run/reboot-required` |

"Last checked" only moves when something runs `apt update`. Raspberry Pi OS does this daily through `apt-daily.timer`. To install security updates automatically too: `sudo apt install unattended-upgrades`. Runs it does are labelled "automatic".

## Security

Anyone on your network can view the dashboard. Recording events needs the token. Don't forward the port to the internet. Use Tailscale or a VPN to check it when you're away from home.

## API

| Method | Path | Returns |
|---|---|---|
| GET | `/api/status` | hardware metrics and one-hour history |
| GET | `/api/events?days=30` | counts per day, totals and recent events |
| POST | `/api/events/{ring_light\|litter_vacuum}` | records an event (token required) |
| GET | `/api/updates` | apt check time, history, pending updates, reboot flag |
