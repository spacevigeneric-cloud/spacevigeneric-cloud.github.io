#!/usr/bin/env python3
"""Phone alerts for the Lakeshore East trains leaving Union between 3:55 and 4:15 PM.

Started by a timer at 3:45 PM (America/Toronto) on weekdays:

  1. Read the Union departures board and pick the Lakeshore East trains scheduled to leave
     in the window (normally two). Look each one up for delays and cancellations.
  2. GO posts the platform about 8 minutes before departure. From 8 minutes before each
     train's expected departure, re-check once a minute and push the platform as soon as it
     shows. A platform is only reported when GO shows one; it is never guessed.
  3. If every train in the window is cancelled or delayed past 4:15, push one alert that
     compares the earliest GO option with a TTC subway route to Danforth GO and says
     which arrives first.

Data (all public; the same JSON the GO Tracker page loads in your browser):
  board : https://www.gotracker.ca/gotracker/mobile/proxy/web/Messages/DeparturesWithCoachCount/Danforth%20GO
  trip  : https://www.gotracker.ca/gotracker/mobile/proxy/web/Schedule/Today/Trip/<number>
  TTC   : https://alerts.ttc.ca/api/alerts/live-alerts
If the board call fails, it falls back to rendering
https://www.gotracker.ca/gotracker/mobile/UnionDeparture/LE/DA in headless Chromium.
With GO_API_KEY set, the board comes from the Metrolinx Open Data API instead.

Delay rule copied from GO Tracker's own code: a stop is delayed when
completeInfo.delaySecond > 180; expected time = actual departure if known, else
scheduled + delaySecond. Cancelled when isCancelled == "1".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import smtplib
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, time as dtime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Toronto")
GT = "https://www.gotracker.ca/gotracker/mobile"
PAGE_URL = f"{GT}/UnionDeparture/LE/DA"
BOARD_URL = f"{GT}/proxy/web/Messages/DeparturesWithCoachCount/Danforth%20GO"
TRIP_URL = f"{GT}/proxy/web/Schedule/Today/Trip/{{}}"
API_URL = "https://api.openmetrolinx.com/OpenDataAPI/api/V1/ServiceUpdate/UnionDepartures/All"
TTC_ALERTS_URL = "https://alerts.ttc.ca/api/alerts/live-alerts"
UA = "Mozilla/5.0 (X11; Linux aarch64) personal-go-platform-check"
NOT_POSTED = "not posted yet"
DELAY_THRESHOLD_S = 180  # GO Tracker's minorDelayThreshold for trains

# Destination: Woodbine & Mortimer. Both routes meet at Woodbine station, then go north on
# Woodbine Ave (walk, or the 91 Woodbine bus).
#   GO : Union -> Danforth GO, walk to Main Street station, Line 2 west one stop to Woodbine.
#   TTC: Line 1 north Union -> Bloor-Yonge, Line 2 east Bloor-Yonge -> Woodbine.
TTC_PATH = {
    "1": ["Union", "King", "Queen", "TMU", "College", "Wellesley", "Bloor-Yonge"],
    "2": ["Bloor-Yonge", "Sherbourne", "Castle Frank", "Broadview", "Chester", "Pape",
          "Donlands", "Greenwood", "Coxwell", "Woodbine", "Main Street"],
}
TTC_ROUTE_STOPS = {"1": TTC_PATH["1"], "2": TTC_PATH["2"][:-1]}  # TTC route ends at Woodbine
GO_LEG_STOPS = {"2": ["Main Street", "Woodbine"]}                 # GO route's subway hop
TTC_ROUTE_TEXT = ("Line 1 north from Union to Bloor-Yonge, Line 2 east to Woodbine, "
                  "then north on Woodbine Ave to Mortimer (walk or 91 Woodbine bus).")
GO_ROUTE_TEXT = ("GO to Danforth GO, walk to Main Street station, Line 2 west one stop to Woodbine, "
                 "then north on Woodbine Ave to Mortimer.")


# ---------------------------------------------------------------- config / helpers

def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_int(name: str, default: int) -> int:
    v = env(name)
    return int(v) if v else default


def load_env_file(path: str) -> None:
    """KEY=VALUE lines; never overrides variables already set in the real environment."""
    if not path or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            parts = shlex.split(val, comments=True, posix=True)
            os.environ.setdefault(key, parts[0] if parts else "")


def log(msg: str) -> None:
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def get_json(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8-sig"))


def fmt(t: datetime | None) -> str:
    return t.strftime("%I:%M %p").lstrip("0").lower() if t else "?"


def clean_platform(value) -> str:
    v = (str(value) if value is not None else "").strip()
    return NOT_POSTED if v in ("", "-", "--", "TBD", "null", "None") else v


def parse_dt(value: str, day: datetime) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    for f in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(value[:19], f).replace(tzinfo=TZ)
        except ValueError:
            pass
    for f in ("%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M%p"):
        try:
            return datetime.combine(day.date(), datetime.strptime(value.upper(), f).time(), tzinfo=TZ)
        except ValueError:
            pass
    return None


# ---------------------------------------------------------------- GO data

@dataclass
class Train:
    trip: str
    sched: datetime                 # scheduled Union departure
    platform: str = NOT_POSTED      # exactly as GO shows it
    status: str = ""                # board "Info" (Proceed / Wait / ...)
    destination: str = ""
    cancelled: bool = False
    delay_s: int = 0
    expected: datetime | None = None          # expected Union departure
    danforth_sched: datetime | None = None
    danforth_expected: datetime | None = None
    platform_sent: bool = False
    missing_sent: bool = False
    cancel_sent: bool = False
    done: bool = False

    @property
    def exp(self) -> datetime:
        return self.expected or self.sched

    @property
    def delayed(self) -> bool:
        return self.delay_s > DELAY_THRESHOLD_S

    @property
    def has_platform(self) -> bool:
        return self.platform != NOT_POSTED

    def delay_text(self) -> str:
        if self.cancelled:
            return "CANCELLED"
        if self.delayed:
            return f"delayed {round(self.delay_s / 60)} min, expected {fmt(self.exp)}"
        return "on time"


def board_from_records(records: list[dict], day: datetime) -> list[dict]:
    out = []
    for r in records:
        low = {k.lower(): v for k, v in r.items()}
        if "lakeshore east" not in str(low.get("service", "Lakeshore East")).lower():
            continue
        t = parse_dt(str(low.get("time", "")), day)
        if t is None:
            continue
        stops = low.get("stops") or []
        dest = (stops[-1].get("name") or stops[-1].get("Name") or "") if stops else ""
        out.append({"trip": str(low.get("number") or low.get("tripnumber") or ""),
                    "time": t, "platform": clean_platform(low.get("platform")),
                    "info": str(low.get("info") or "").split(" / ")[0].strip(),
                    "destination": dest})
    return out


def board_direct(day: datetime) -> list[dict]:
    data = get_json(BOARD_URL)
    if not isinstance(data, dict) or data.get("trips") is None:
        raise RuntimeError(f"unexpected board response: {str(data)[:120]}")
    return board_from_records(data["trips"], day)


def board_api(key: str, day: datetime) -> list[dict]:
    data = get_json(API_URL + "?" + urllib.parse.urlencode({"key": key}))
    meta = data.get("Metadata") or {}
    if str(meta.get("ErrorCode", "200")) not in ("200", "", "None"):
        raise RuntimeError(f"API error {meta.get('ErrorCode')}: {meta.get('ErrorMessage')}")
    trips = (data.get("AllDepartures") or {}).get("Trip") or []
    return board_from_records([trips] if isinstance(trips, dict) else trips, day)


def board_browser(day: datetime, timeout_s: int = 45) -> list[dict]:
    """Fallback: render the GO Tracker page and read the board JSON it loads, else its rows."""
    from playwright.sync_api import sync_playwright
    feed: dict = {}
    launch = {"headless": True}
    if env("CHROMIUM_PATH"):
        launch["executable_path"] = env("CHROMIUM_PATH")
    with sync_playwright() as p:
        browser = p.chromium.launch(**launch)
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort()
                       if route.request.resource_type in ("image", "font", "media")
                       or "google" in route.request.url else route.continue_())

            def on_response(resp):
                if "/DeparturesWithCoachCount/" in resp.url and resp.status == 200:
                    try:
                        feed["data"] = json.loads(resp.body().decode("utf-8-sig"))
                    except Exception:
                        pass
            page.on("response", on_response)
            page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            page.wait_for_selector("li.departure-row", timeout=timeout_s * 1000)
            page.wait_for_timeout(500)
            rows = page.eval_on_selector_all("li.departure-row", """els => els.map(li => {
                const c = n => ((li.querySelector(`[aria-describedby="${n}"]`) || {}).innerText || '').trim();
                const a = li.querySelector('a');
                return {destination: c('Destination'), time: c('Scheduled'), platform: c('Pltfrm'),
                        info: c('Info'), trip: a ? a.getAttribute('href').split('/').pop() : ''};
            })""")
        finally:
            browser.close()
    if isinstance(feed.get("data"), dict) and feed["data"].get("trips") is not None:
        return board_from_records(feed["data"]["trips"], day)
    out = []
    for r in rows:
        t = parse_dt(r["time"], day)
        if t:
            out.append({"trip": r["trip"], "time": t, "platform": clean_platform(r["platform"]),
                        "info": r["info"], "destination": r["destination"]})
    return out


def get_board(day: datetime) -> list[dict]:
    if env("GO_API_KEY"):
        try:
            return board_api(env("GO_API_KEY"), day)
        except Exception as exc:
            log(f"Open Data API failed ({exc}); using GO Tracker")
    try:
        return board_direct(day)
    except Exception as exc:
        log(f"board JSON failed ({exc}); rendering the page in Chromium")
        return board_browser(day)


def stop_times(stop: dict, day: datetime) -> tuple[datetime | None, int, datetime | None, bool]:
    """(scheduled, delay seconds, expected, cancelled) for one stop of a trip, GO Tracker's way."""
    sched = parse_dt(stop.get("schDeparture") or stop.get("schArrival") or "", day)
    cancelled = str(stop.get("isCancelled")) == "1"
    ci = stop.get("completeInfo") or {}
    delay = int(ci.get("delaySecond") or 0)
    exp = parse_dt(str(ci.get("actDeparture") or ""), day) if ci else None
    if exp is None and sched is not None:
        exp = sched + timedelta(seconds=max(delay, 0))
    return sched, delay, exp, cancelled


def update_trip(t: Train, day: datetime) -> None:
    data = get_json(TRIP_URL.format(urllib.parse.quote(t.trip)))
    trips = data.get("commitmentTrip") or []
    if not trips:
        return
    stops = trips[0].get("stop") or []
    union = next((s for s in stops if "union" in str(s.get("name", "")).lower()), None)
    danf = next((s for s in stops if "danforth" in str(s.get("name", "")).lower()), None)
    if union:
        _, t.delay_s, exp, t.cancelled = stop_times(union, day)
        t.expected = exp if t.delay_s > DELAY_THRESHOLD_S else t.sched
    if danf:
        d_sched, d_delay, d_exp, d_cancel = stop_times(danf, day)
        t.danforth_sched = d_sched
        delay = d_delay if d_delay else t.delay_s
        t.danforth_expected = d_sched + timedelta(seconds=max(delay, 0)) if d_sched else None
        if d_cancel:
            t.cancelled = True  # does not stop at Danforth today


# ---------------------------------------------------------------- TTC

def ttc_alerts(now: datetime, path: dict | None = None) -> tuple[list[str], list[str]]:
    """(disruptions, notes) on the given Line 1 / Line 2 stations. Disruptions are unplanned
    alerts that aren't minor; planned daytime closures are notes; slow zones are ignored."""
    path = path or TTC_ROUTE_STOPS
    data = get_json(TTC_ALERTS_URL)
    bad, notes = [], []
    for a in data.get("routes") or []:
        if a.get("routeType") != "Subway" or str(a.get("route")) not in path:
            continue
        touched = set(a.get("stopIDList") or []) | {a.get("stopStart"), a.get("stopEnd")}
        if not touched & set(path[str(a["route"])]):
            continue
        start = parse_dt(str((a.get("activePeriod") or {}).get("start", ""))[:19], now)
        if start and start.replace(tzinfo=ZoneInfo("UTC")) > now:
            continue
        text = a.get("headerText") or a.get("title") or ""
        if "Early Closure" in (a.get("effectDesc") or "") or re.search(r"nightly|starting 1[01]:\d\d p\.m\.", text):
            continue  # planned overnight work; irrelevant at 4 PM
        if a.get("alertType") != "Planned" and a.get("severity") != "Minor":
            bad.append(text)
        elif "Reduced Speed" not in (a.get("effectDesc") or ""):
            notes.append(text)
    return bad, notes


# ---------------------------------------------------------------- notifications

def ascii_header(s: str) -> str:
    return s.encode("ascii", "replace").decode()


def push_ntfy(title: str, body: str, priority: str, tags: str) -> None:
    topic = env("NTFY_TOPIC")
    if not topic:
        raise SystemExit("NTFY_TOPIC is not set")
    url = env("NTFY_URL", "https://ntfy.sh").rstrip("/") + "/" + urllib.parse.quote(topic)
    headers = {"Title": ascii_header(title), "Priority": priority, "Tags": tags,
               "Click": PAGE_URL, "User-Agent": UA}
    if env("NTFY_TOKEN"):
        headers["Authorization"] = "Bearer " + env("NTFY_TOKEN")
    req = urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def send_email(subject: str, body: str) -> None:
    mode = env("MAIL_MODE", "sendmail").lower()
    to, sender = env("MAIL_TO"), env("MAIL_FROM", env("MAIL_TO"))
    if mode == "command":  # your existing mailer: subject as last arg, body on stdin
        subprocess.run(shlex.split(env("MAIL_COMMAND")) + [subject], input=body.encode(),
                       check=True, timeout=120)
        return
    if not to:
        raise SystemExit("MAIL_TO is not set")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid()
    msg.set_content(body)
    if mode == "sendmail":
        subprocess.run([env("SENDMAIL", "/usr/sbin/sendmail"), "-t", "-i"],
                       input=msg.as_bytes(), check=True, timeout=120)
    elif mode == "smtp":
        with smtplib.SMTP(env("SMTP_HOST", "smtp.gmail.com"), env_int("SMTP_PORT", 587), timeout=60) as s:
            s.starttls()
            s.login(env("SMTP_USER", sender), env("SMTP_PASSWORD"))
            s.send_message(msg)
    else:
        raise SystemExit(f"Unknown MAIL_MODE {mode!r}")


class Notifier:
    def __init__(self, channels: str, dry_run: bool):
        self.channels = [c.strip() for c in channels.split(",") if c.strip()]
        self.dry_run = dry_run

    def send(self, title: str, body: str, priority: str = "default", tags: str = "train") -> None:
        log(f"NOTIFY {title}")
        if self.dry_run:
            print(f"--- {title}  [priority {priority}]\n{body}\n", flush=True)
            return
        for ch in self.channels:
            try:
                if ch == "ntfy":
                    push_ntfy(title, body, priority, tags)
                elif ch == "email":
                    send_email("[Pi platform] " + title, body + f"\n\n{PAGE_URL}\n")
                else:
                    log(f"unknown NOTIFY channel {ch!r}")
            except Exception as exc:
                log(f"{ch} failed: {exc}")


# ---------------------------------------------------------------- the routine

class Routine:
    def __init__(self, args, day: datetime):
        self.day = day
        self.start = datetime.combine(day.date(), hhmm(args.start or env("WINDOW_START", "15:55")), tzinfo=TZ)
        self.end = datetime.combine(day.date(), hhmm(args.end or env("WINDOW_END", "16:15")), tzinfo=TZ)
        self.lead = timedelta(minutes=env_int("PLATFORM_LEAD_MIN", 8))
        self.poll = env_int("POLL_SECONDS", 60)
        self.ttc_minutes = env_int("TTC_MINUTES", 50)       # Union -> Woodbine & Mortimer
        self.go_last_leg = env_int("GO_LAST_LEG_MIN", 25)   # Danforth GO -> Woodbine & Mortimer
        self.go_pref = env_int("GO_PREFERENCE_MIN", 10)     # take GO unless TTC beats it by more
        self.dest = env("DEST_NAME", "Woodbine & Mortimer")
        ready = env("READY_AT")  # when you can be at Union; default = window start
        self.ready = datetime.combine(day.date(), hhmm(ready), tzinfo=TZ) if ready else self.start
        self.notify = Notifier(env("NOTIFY", "ntfy"), args.dry_run)
        self.trains: dict[str, Train] = {}
        self.later: list[dict] = []  # board rows after the window (fallback GO options)
        self.alert_sent = False
        self.stop_at = self.end + timedelta(minutes=env_int("STOP_AFTER_MIN", 20))

    # -- data refresh
    def refresh(self, full: bool) -> None:
        board = get_board(self.day)
        for row in board:
            if self.start <= row["time"] <= self.end:
                t = self.trains.setdefault(row["trip"] or row["time"].isoformat(),
                                           Train(trip=row["trip"], sched=row["time"]))
                t.platform = row["platform"] if row["platform"] != NOT_POSTED or not t.has_platform else t.platform
                t.status, t.destination = row["info"], row["destination"]
        self.later = [r for r in board if r["time"] > self.end]
        # A window train missing from a later board has left (or was dropped): stop tracking it.
        on_board = {r["trip"] for r in board}
        for t in self.trains.values():
            if not t.done and t.trip and t.trip not in on_board and datetime.now(TZ) > t.sched:
                t.done = True
        for t in self.trains.values():
            if t.done or not t.trip:
                continue
            if full or datetime.now(TZ) >= t.exp - self.lead - timedelta(minutes=2):
                try:
                    update_trip(t, self.day)
                except Exception as exc:
                    log(f"trip {t.trip} lookup failed: {exc}")

    # -- messages
    def push_platform(self, t: Train) -> None:
        extra = "" if not t.delayed else f" (delayed {round(t.delay_s / 60)} min, expected {fmt(t.exp)})"
        danf = t.danforth_expected or t.danforth_sched
        arrive = (f"\nDanforth GO {fmt(danf)}, {self.dest} about "
                  f"{fmt(danf + timedelta(minutes=self.go_last_leg))}.") if danf else ""
        self.notify.send(f"{fmt(t.sched)} GO: Platform {t.platform}",
                         f"Lakeshore East {fmt(t.sched)} from Union to {t.destination or 'east'}"
                         f"{extra}.\nPlatform {t.platform}. Status: {t.status or 'n/a'}.{arrive}",
                         priority="high", tags="train,station")
        t.platform_sent = True

    def push_missing(self, t: Train) -> None:
        self.notify.send(f"{fmt(t.sched)} GO: platform not posted yet",
                         f"GO has not shown a platform for the {fmt(t.sched)} Lakeshore East train "
                         f"(expected {fmt(t.exp)}). Not guessing; check the departure boards. "
                         "You'll get another alert if it posts.", priority="default", tags="hourglass")
        t.missing_sent = True

    def push_cancel(self, t: Train) -> None:
        self.notify.send(f"{fmt(t.sched)} GO cancelled",
                         f"The {fmt(t.sched)} Lakeshore East train from Union is cancelled "
                         "(or no longer stops at Danforth GO).", priority="high", tags="warning")
        t.cancel_sent = True

    def check_no_train(self, now: datetime) -> None:
        """Alert once if no train in the window will actually leave by WINDOW_END."""
        if self.alert_sent:
            return
        viable = [t for t in self.trains.values() if not t.cancelled and t.exp <= self.end]
        if viable:
            return
        self.alert_sent = True

        # Earliest GO option (delayed window trains or later trains), as arrival at the destination.
        leg = timedelta(minutes=self.go_last_leg)
        options: list[tuple[datetime, str]] = []
        for t in self.trains.values():
            if not t.cancelled:
                options.append(((t.danforth_expected or t.exp + timedelta(minutes=13)) + leg,
                                f"{fmt(t.sched)} train, {t.delay_text()}"))
        for row in self.later[:3]:
            lt = Train(trip=row["trip"], sched=row["time"])
            try:
                update_trip(lt, self.day)
            except Exception as exc:
                log(f"trip {lt.trip} lookup failed: {exc}")
            if not lt.cancelled:
                options.append(((lt.danforth_expected or lt.exp + timedelta(minutes=13)) + leg,
                                f"{fmt(lt.sched)} train, {lt.delay_text()}"))
        options.sort()
        go_arr, go_desc = options[0] if options else (None, "no Lakeshore East train listed")

        ttc_leave = max(now, self.ready)
        ttc_arr = ttc_leave + timedelta(minutes=self.ttc_minutes)
        try:
            bad, notes = ttc_alerts(now)
            go_leg_bad, _ = ttc_alerts(now, GO_LEG_STOPS)
        except Exception as exc:
            bad, notes, go_leg_bad = [], [f"(couldn't read TTC alerts: {exc})"], []

        why = ", ".join(f"{fmt(t.sched)} {t.delay_text()}" for t in self.trains.values()) or \
            "no Lakeshore East trains listed in the window"
        lines = [f"No GO train will leave Union by {fmt(self.end)}: {why}.", ""]
        if go_arr:
            lines.append(f"GO: {go_desc} -> {self.dest} about {fmt(go_arr)}.")
            lines.append("  Route: " + GO_ROUTE_TEXT)
        else:
            lines.append(f"GO: {go_desc}.")
        if go_leg_bad:
            lines.append("  Line 2 problem between Main Street and Woodbine (walk from Danforth GO instead):")
            lines += [f"  - {b}" for b in go_leg_bad]
        lines.append(f"TTC: leave Union {'now' if ttc_leave == now else 'at ' + fmt(ttc_leave)} -> "
                     f"{self.dest} about {fmt(ttc_arr)} (about {self.ttc_minutes} min).")
        lines.append("  Route: " + TTC_ROUTE_TEXT)
        if bad:
            lines.append("  TTC disruption on this route right now:")
            lines += [f"  - {b}" for b in bad]
        lines += [f"  Note: {n}" for n in notes]
        lines.append("")
        gap = int((go_arr - ttc_arr).total_seconds() // 60) if go_arr else None
        if bad and go_arr:
            pick = "Take the GO train (the TTC route has an active disruption)."
        elif go_arr is None:
            pick = "Take the TTC (no GO train found)."
        elif gap > self.go_pref:
            pick = f"Take the TTC: about {gap} min faster, more than your {self.go_pref}-min GO preference."
        elif gap > 0:
            pick = f"Take the GO train: TTC is only about {gap} min faster (within your {self.go_pref}-min preference)."
        else:
            pick = f"Take the GO train: about {-gap} min faster than TTC."
        lines.append(pick)
        lines.append("Times are estimates from typical travel times, not a live trip plan.")
        self.notify.send(f"GO delay: no train by {fmt(self.end)}", "\n".join(lines),
                         priority="urgent", tags="rotating_light")

    # -- main loop
    def run(self) -> None:
        self.refresh(full=True)
        now = datetime.now(TZ)
        if self.trains:
            log("window trains: " + "; ".join(f"{fmt(t.sched)} #{t.trip} {t.delay_text()}, "
                                              f"platform {t.platform}" for t in self.trains.values()))
        else:
            log("no Lakeshore East trains in the window")
        if env("PUSH_SCHEDULE", "0") == "1" and self.trains:
            self.notify.send("Today's GO trains", "\n".join(
                f"{fmt(t.sched)} ({t.delay_text()})" for t in self.trains.values()), priority="low")

        while True:
            now = datetime.now(TZ)
            for t in self.trains.values():
                if t.done:
                    continue
                if t.cancelled:
                    if not t.cancel_sent:
                        self.push_cancel(t)
                    t.done = True
                elif t.has_platform and now >= t.exp - self.lead - timedelta(minutes=2):
                    if not t.platform_sent:
                        self.push_platform(t)
                    t.done = True
                elif now >= t.exp - timedelta(minutes=3) and not t.missing_sent:
                    self.push_missing(t)
                if not t.done and now > t.exp + timedelta(minutes=2):
                    t.done = True  # gone without a platform ever showing
            self.check_no_train(now)

            pending = [t for t in self.trains.values() if not t.done]
            if not pending or now >= self.stop_at:
                break
            next_due = min(max(t.exp - self.lead, now + timedelta(seconds=self.poll)) for t in pending)
            wait = max(5.0, (next_due - datetime.now(TZ)).total_seconds())
            log(f"next check {next_due:%H:%M:%S}")
            time.sleep(wait)
            try:
                self.refresh(full=False)
            except Exception as exc:
                log(f"refresh failed: {exc}")
        log("done")


def hhmm(s: str) -> dtime:
    return datetime.strptime(s, "%H:%M").time()


def main() -> int:
    ap = argparse.ArgumentParser(description="GO Lakeshore East platform alerts")
    ap.add_argument("--config", default=os.path.expanduser("~/.config/go-platform.env"))
    ap.add_argument("--start", help="window start HH:MM (default WINDOW_START or 15:55)")
    ap.add_argument("--end", help="window end HH:MM (default WINDOW_END or 16:15)")
    ap.add_argument("--dry-run", action="store_true", help="print notifications instead of sending")
    ap.add_argument("--force", action="store_true", help="run even on a weekend")
    ap.add_argument("--test-notify", action="store_true", help="send one test notification and exit")
    args = ap.parse_args()
    load_env_file(args.config)

    if args.test_notify:
        Notifier(env("NOTIFY", "ntfy"), args.dry_run).send(
            "GO platform test", "If you can read this, Pi notifications work.", tags="white_check_mark")
        return 0
    now = datetime.now(TZ)
    if now.weekday() >= 5 and not args.force:
        log("weekend; nothing to do")
        return 0
    Routine(args, now).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
