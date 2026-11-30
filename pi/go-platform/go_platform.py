#!/usr/bin/env python3
"""Email the Union Station platforms for Lakeshore East trains leaving 4:00-4:15 PM.

Data sources, in order of preference:
  1. Metrolinx Open Data API (only if GO_API_KEY is set):
     GET https://api.openmetrolinx.com/OpenDataAPI/api/V1/ServiceUpdate/UnionDepartures/All?key=...
  2. GO Tracker mobile page in headless Chromium (Playwright):
     https://www.gotracker.ca/gotracker/mobile/UnionDeparture/LE/DA
     The page's own app loads departures as JSON from
     /gotracker/mobile/proxy/web/Messages/DeparturesWithCoachCount/<station>; we read that
     response as the browser receives it and fall back to the rendered rows
     (li.departure-row, cells marked aria-describedby="Scheduled|Pltfrm|Info").

A platform is only reported when the source shows one. "-" or blank is "not posted yet".

Polite by design: one page load (about 4 small requests) per attempt, the browser is closed
between attempts (the open page would otherwise poll every 10 s), at most MAX_ATTEMPTS
attempts, and it stops early once every train in the window has a platform.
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
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Toronto")
PAGE_URL = "https://www.gotracker.ca/gotracker/mobile/UnionDeparture/LE/DA"
FEED_PATH = "/proxy/web/Messages/DeparturesWithCoachCount/"
API_URL = "https://api.openmetrolinx.com/OpenDataAPI/api/V1/ServiceUpdate/UnionDepartures/All"
NOT_POSTED = "not posted yet"


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def load_env_file(path: str) -> None:
    """Read KEY=VALUE lines (shell-style quoting ok) without overriding the real environment."""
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


@dataclass
class Train:
    time: datetime
    platform: str  # exactly what the source shows, or NOT_POSTED
    status: str
    trip: str = ""
    destination: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def has_platform(self) -> bool:
        return self.platform != NOT_POSTED


def clean_platform(value) -> str:
    v = (str(value) if value is not None else "").strip()
    return NOT_POSTED if v in ("", "-", "--", "—", "TBD", "null", "None") else v


def clean_status(value) -> str:
    # GO sends bilingual text like "Proceed / Avancez"; keep the English half.
    v = (str(value) if value is not None else "").strip()
    return v.split(" / ")[0].strip() or "no status shown"


def parse_time(value: str, today: datetime) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(value[:19], fmt).replace(tzinfo=TZ)
        except ValueError:
            pass
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):  # rendered "4:23 pm"
        try:
            t = datetime.strptime(value.upper(), fmt).time()
            return datetime.combine(today.date(), t, tzinfo=TZ)
        except ValueError:
            pass
    return None


# Fields we already show; anything else non-trivial in a trip record is kept as "extra"
# so a delay/expected-time field shows up in the email if GO ever adds one.
_KNOWN = {"info", "number", "tripnumber", "platform", "service", "servicetype", "time",
          "stops", "coachcount", "scheduledcoachcount", "isexpress"}


def trains_from_records(records: list[dict], today: datetime) -> list[Train]:
    out = []
    for r in records:
        low = {k.lower(): v for k, v in r.items()}
        if "lakeshore east" not in str(low.get("service", "Lakeshore East")).lower():
            continue
        t = parse_time(str(low.get("time", "")), today)
        if t is None:
            continue
        stops = low.get("stops") or []
        dest = stops[-1].get("name", stops[-1].get("Name", "")) if stops else ""
        extra = {k: v for k, v in r.items() if k.lower() not in _KNOWN and v not in (None, "", [], {})}
        out.append(Train(
            time=t,
            platform=clean_platform(low.get("platform")),
            status=clean_status(low.get("info")),
            trip=str(low.get("number") or low.get("tripnumber") or ""),
            destination=dest,
            extra=extra,
        ))
    return out


def fetch_api(key: str, today: datetime, timeout: int = 30) -> list[Train]:
    url = API_URL + "?" + urllib.parse.urlencode({"key": key})
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8-sig"))
    meta = data.get("Metadata") or {}
    if str(meta.get("ErrorCode", "200")) not in ("200", "", "None"):
        raise RuntimeError(f"API error {meta.get('ErrorCode')}: {meta.get('ErrorMessage')}")
    trips = ((data.get("AllDepartures") or {}).get("Trip")) or []
    if isinstance(trips, dict):
        trips = [trips]
    return trains_from_records(trips, today)


def page_tags(text: str) -> str:
    text = " ".join((text or "").split())
    return "" if re.fullmatch(r"(\d+ Coaches)?", text) else text


def fetch_page(today: datetime, timeout_s: int = 45) -> list[Train]:
    from playwright.sync_api import sync_playwright

    feed: dict = {}
    launch = {"headless": True}
    if env("CHROMIUM_PATH"):
        launch["executable_path"] = env("CHROMIUM_PATH")
    with sync_playwright() as p:
        browser = p.chromium.launch(**launch)
        try:
            page = browser.new_page()
            # Skip images/fonts/analytics: fewer requests to GO, faster on a Pi.
            page.route("**/*", lambda route: route.abort()
                       if route.request.resource_type in ("image", "font", "media")
                       or "googletagmanager" in route.request.url
                       or "google-analytics" in route.request.url
                       else route.continue_())

            def on_response(resp):
                if FEED_PATH in resp.url and resp.status == 200:
                    try:
                        feed["data"] = json.loads(resp.body().decode("utf-8-sig"))
                    except Exception as exc:  # keep the DOM fallback alive
                        feed["error"] = repr(exc)

            page.on("response", on_response)
            page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            # Wait until the app has rendered rows, or explicitly shows none.
            page.wait_for_selector("li.departure-row, .no-departures, .no-data",
                                   timeout=timeout_s * 1000)
            page.wait_for_timeout(500)

            rows = page.eval_on_selector_all(
                "li.departure-row",
                """els => els.map(li => {
                    const cell = n => (li.querySelector(`[aria-describedby="${n}"]`) || {}).innerText || '';
                    const a = li.querySelector('a');
                    return {destination: cell('Destination').trim(), time: cell('Scheduled').trim(),
                            platform: cell('Pltfrm').trim(), info: cell('Info').trim(),
                            tags: (li.querySelector('.tags-container') || {}).innerText || '',
                            href: a ? a.getAttribute('href') : ''};
                })""",
            )
        finally:
            browser.close()

    data = feed.get("data")
    if isinstance(data, dict) and data.get("trips") is not None:
        trains = trains_from_records(data["trips"], today)
        # Keep anything the rendered row shows beyond the coach count (e.g. a delay tag).
        by_trip = {r["href"].rsplit("/", 1)[-1]: r for r in rows if r.get("href")}
        for t in trains:
            tags = page_tags(by_trip.get(t.trip, {}).get("tags", ""))
            if tags:
                t.extra["page tags"] = tags
        return trains

    # Fallback: rendered rows only.
    trains = []
    for r in rows:
        t = parse_time(r["time"], today)
        if t is None:
            continue
        trains.append(Train(time=t, platform=clean_platform(r["platform"]),
                            status=clean_status(r["info"]),
                            trip=(r.get("href") or "").rsplit("/", 1)[-1],
                            destination=r["destination"],
                            extra={"page tags": page_tags(r["tags"])} if page_tags(r["tags"]) else {}))
    return trains


def get_trains(today: datetime) -> tuple[list[Train], str]:
    key = env("GO_API_KEY")
    if key:
        try:
            return fetch_api(key, today), "Metrolinx Open Data API"
        except Exception as exc:
            print(f"API failed ({exc}); falling back to GO Tracker page", file=sys.stderr)
    return fetch_page(today), "GO Tracker page (gotracker.ca)"


def in_window(trains: list[Train], start: datetime, end: datetime) -> list[Train]:
    return sorted((t for t in trains if start <= t.time <= end), key=lambda t: t.time)


def fmt_time(t: datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0").lower()


def build_email(selected: list[Train], start: datetime, end: datetime, source: str,
                attempts: list[str], error: str | None) -> tuple[str, str]:
    window = f"{fmt_time(start)}-{fmt_time(end)}"
    if error and not selected:
        subject = f"[Pi platform] LE Union {window}: could not read departures"
    elif not selected:
        subject = f"[Pi platform] LE Union {window}: no Lakeshore East trains listed"
    else:
        bits = [f"{fmt_time(t.time)} " + (f"Plt {t.platform}" if t.has_platform else "no platform yet")
                for t in selected]
        subject = f"[Pi platform] LE Union {window}: " + "; ".join(bits)

    lines = [f"Lakeshore East departures from Union Station, {start:%a %b %d}, {window}", ""]
    if selected:
        for t in selected:
            lines.append(f"  {fmt_time(t.time):>8}  Platform: {t.platform:<16} Status: {t.status}")
            detail = []
            if t.destination:
                detail.append(f"to {t.destination}")
            if t.trip:
                detail.append(f"trip {t.trip}")
            for k, v in t.extra.items():
                if k.lower() in ("coachcount",):
                    continue
                detail.append(f"{k}: {v}")
            if detail:
                lines.append(" " * 12 + ", ".join(detail))
        if any(not t.has_platform for t in selected):
            lines += ["", "A platform marked 'not posted yet' was not shown by GO at the last check. "
                          "It has not been guessed; check the boards or GO Tracker before you board."]
    elif error:
        lines.append(f"Could not read departures: {error}")
        lines.append("No platform information is available. Check the boards or GO Tracker.")
    else:
        lines.append("GO did not list any Lakeshore East trains leaving Union in this window "
                     "at the last check (the board only shows upcoming trains; service "
                     "adjustments can also remove trips).")
    lines += ["", f"Source: {source}", f"Page: {PAGE_URL}", "Checks: " + "; ".join(attempts)]
    return subject, "\n".join(lines) + "\n"


def send_email(subject: str, body: str) -> None:
    mode = env("MAIL_MODE", "sendmail").lower()
    to = env("MAIL_TO")
    sender = env("MAIL_FROM", to)
    if mode == "print":
        print(f"Subject: {subject}\n\n{body}")
        return
    if mode == "command":
        # Hand off to your existing mailer: subject as $1, body on stdin.
        cmd = shlex.split(env("MAIL_COMMAND")) + [subject]
        subprocess.run(cmd, input=body.encode(), check=True, timeout=120)
        return
    if not to:
        raise SystemExit("MAIL_TO is not set")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid()
    msg.set_content(body)
    if mode == "sendmail":  # msmtp-mta / ssmtp / postfix all provide this
        subprocess.run([env("SENDMAIL", "/usr/sbin/sendmail"), "-t", "-i"],
                       input=msg.as_bytes(), check=True, timeout=120)
    elif mode == "smtp":  # e.g. Gmail with an app password
        host, port = env("SMTP_HOST", "smtp.gmail.com"), int(env("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls()
            s.login(env("SMTP_USER", sender), env("SMTP_PASSWORD"))
            s.send_message(msg)
    else:
        raise SystemExit(f"Unknown MAIL_MODE {mode!r} (use sendmail, smtp, command or print)")


def hhmm(s: str) -> dtime:
    return datetime.strptime(s, "%H:%M").time()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=os.path.expanduser("~/.config/go-platform.env"))
    ap.add_argument("--start", help="window start HH:MM (default WINDOW_START or 16:00)")
    ap.add_argument("--end", help="window end HH:MM (default WINDOW_END or 16:15)")
    ap.add_argument("--attempts", type=int, help="max page loads (default MAX_ATTEMPTS or 4)")
    ap.add_argument("--interval", type=int, help="seconds between loads (default RETRY_SECONDS or 180)")
    ap.add_argument("--dry-run", action="store_true", help="print the email instead of sending")
    ap.add_argument("--force", action="store_true", help="run even on a weekend")
    args = ap.parse_args()
    load_env_file(args.config)

    now = datetime.now(TZ)
    if now.weekday() >= 5 and not args.force:
        print("Weekend; nothing to do.")
        return 0
    start = datetime.combine(now.date(), hhmm(args.start or env("WINDOW_START", "16:00")), tzinfo=TZ)
    end = datetime.combine(now.date(), hhmm(args.end or env("WINDOW_END", "16:15")), tzinfo=TZ)
    attempts = args.attempts or int(env("MAX_ATTEMPTS", "4"))
    interval = args.interval if args.interval is not None else int(env("RETRY_SECONDS", "180"))

    selected: list[Train] = []
    source, error, log = "none", None, []
    for i in range(1, attempts + 1):
        stamp = datetime.now(TZ).strftime("%H:%M:%S")
        try:
            trains, source = get_trains(now)
            got = in_window(trains, start, end)
            # Never drop a platform seen earlier just because a train has left the board.
            seen = {t.trip or t.time: t for t in selected}
            for t in got:
                old = seen.get(t.trip or t.time)
                if old and old.has_platform and not t.has_platform:
                    t.platform = old.platform  # shown earlier; not a guess
                seen[t.trip or t.time] = t
            selected = sorted(seen.values(), key=lambda t: t.time)
            error = None
            posted = sum(t.has_platform for t in selected)
            log.append(f"{stamp} {posted}/{len(selected)} posted")
            print(f"[{stamp}] attempt {i}: {len(trains)} LE trains on board, "
                  f"{len(selected)} in window, {posted} with platform", file=sys.stderr)
            if selected and posted == len(selected):
                break
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc).strip().splitlines()[0] if str(exc).strip() else exc!r}"
            log.append(f"{stamp} failed")
            print(f"[{stamp}] attempt {i} failed: {error}", file=sys.stderr)
        if i < attempts:
            time.sleep(interval)

    subject, body = build_email(selected, start, end, source, log, error)
    if args.dry_run:
        print(f"Subject: {subject}\n\n{body}")
    else:
        send_email(subject, body)
        print(f"Sent: {subject}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
