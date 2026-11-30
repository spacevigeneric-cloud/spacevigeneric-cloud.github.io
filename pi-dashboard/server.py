#!/usr/bin/env python3
"""Raspberry Pi home dashboard server.

Standard library only (Python 3.9+). Serves:
  GET  /                      dashboard page (static/index.html)
  GET  /api/status            hardware metrics + 1h history
  GET  /api/events?days=30    Ring->light and litter->vacuum counts + recent log
  POST /api/events/<type>     record an event (needs token), types in EVENT_TYPES
  GET  /api/updates           apt: last check, pending upgrades, install history

Configuration (environment variables):
  DASH_HOST      bind address            (default 0.0.0.0)
  DASH_PORT      port                    (default 8080)
  DASH_TOKEN     secret for POST /api/events (required to record events)
  DASH_DB        SQLite file             (default ./dashboard.db)
  DASH_DEBOUNCE  ignore repeat events of the same type within N seconds (default 60)
"""

import glob
import gzip
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
HOST = os.environ.get("DASH_HOST", "0.0.0.0")
PORT = int(os.environ.get("DASH_PORT", "8080"))
TOKEN = os.environ.get("DASH_TOKEN", "")
DB_PATH = os.environ.get("DASH_DB", os.path.join(HERE, "dashboard.db"))
DEBOUNCE = int(os.environ.get("DASH_DEBOUNCE", "60"))

EVENT_TYPES = {
    "ring_light": "Ring turned the light on",
    "litter_vacuum": "Litter box triggered the vacuum",
}

SAMPLE_SECONDS = 5
HISTORY_POINTS = 720  # 1 hour at 5 s


# ---------------------------------------------------------------- helpers

def read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def run(cmd, timeout=10):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def vcgencmd(*args):
    exe = shutil.which("vcgencmd")
    return run([exe, *args], timeout=3) if exe else None


# ---------------------------------------------------------------- hardware

class Sampler:
    """Samples counters every few seconds and keeps a rolling history."""

    def __init__(self):
        self.lock = threading.Lock()
        self.history = deque(maxlen=HISTORY_POINTS)
        self.latest = {}
        self._prev_cpu = None
        self._prev_net = None
        self._prev_disk = None
        self._prev_t = None

    @staticmethod
    def _cpu_times():
        cores = {}
        with open("/proc/stat") as f:
            for line in f:
                if not line.startswith("cpu"):
                    break
                parts = line.split()
                vals = list(map(int, parts[1:]))
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                cores[parts[0]] = (sum(vals), idle)
        return cores

    @staticmethod
    def _net_bytes():
        rx = tx = 0
        try:
            with open("/proc/net/dev") as f:
                for line in f.readlines()[2:]:
                    name, data = line.split(":", 1)
                    if name.strip() == "lo":
                        continue
                    d = data.split()
                    rx += int(d[0])
                    tx += int(d[8])
        except OSError:
            pass
        return rx, tx

    @staticmethod
    def _disk_bytes():
        rd = wr = 0
        try:
            with open("/proc/diskstats") as f:
                for line in f:
                    p = line.split()
                    name = p[2]
                    # whole devices only: sda, nvme0n1, mmcblk0
                    if re.fullmatch(r"(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+)", name):
                        rd += int(p[5]) * 512
                        wr += int(p[9]) * 512
        except OSError:
            pass
        return rd, wr

    def sample(self):
        now = time.time()
        cpu = self._cpu_times()
        net = self._net_bytes()
        disk = self._disk_bytes()
        result = {"cpu": None, "cores": [], "net_rx": 0, "net_tx": 0, "disk_r": 0, "disk_w": 0}
        if self._prev_cpu:
            dt = max(now - self._prev_t, 0.001)
            for name, (total, idle) in cpu.items():
                pt, pi = self._prev_cpu.get(name, (total, idle))
                dtot = total - pt
                usage = 0.0 if dtot <= 0 else 100.0 * (1 - (idle - pi) / dtot)
                if name == "cpu":
                    result["cpu"] = round(usage, 1)
                else:
                    result["cores"].append(round(usage, 1))
            result["net_rx"] = max(0, (net[0] - self._prev_net[0]) / dt)
            result["net_tx"] = max(0, (net[1] - self._prev_net[1]) / dt)
            result["disk_r"] = max(0, (disk[0] - self._prev_disk[0]) / dt)
            result["disk_w"] = max(0, (disk[1] - self._prev_disk[1]) / dt)
        self._prev_cpu, self._prev_net, self._prev_disk, self._prev_t = cpu, net, disk, now

        mem = meminfo()
        temp = cpu_temp()
        point = {
            "t": int(now),
            "cpu": result["cpu"],
            "temp": temp,
            "mem": mem["used_pct"],
            "rx": round(result["net_rx"]),
            "tx": round(result["net_tx"]),
        }
        with self.lock:
            self.latest = result
            if result["cpu"] is not None:
                self.history.append(point)

    def loop(self):
        while True:
            try:
                self.sample()
            except Exception as exc:  # keep sampling no matter what
                print("sampler error:", exc, flush=True)
            time.sleep(SAMPLE_SECONDS)

    def snapshot(self):
        with self.lock:
            return dict(self.latest), list(self.history)


def cpu_temp():
    raw = read("/sys/class/thermal/thermal_zone0/temp")
    if raw and raw.lstrip("-").isdigit():
        return round(int(raw) / 1000, 1)
    out = vcgencmd("measure_temp")  # temp=48.3'C
    m = re.search(r"([\d.]+)", out or "")
    return float(m.group(1)) if m else None


def meminfo():
    info = {}
    for line in (read("/proc/meminfo", "") or "").splitlines():
        k, _, v = line.partition(":")
        info[k] = int(v.split()[0]) * 1024 if v.split() else 0
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = total - avail
    stot = info.get("SwapTotal", 0)
    sused = stot - info.get("SwapFree", 0)
    return {
        "total": total, "used": used, "available": avail,
        "used_pct": round(100 * used / total, 1) if total else None,
        "swap_total": stot, "swap_used": sused,
        "swap_pct": round(100 * sused / stot, 1) if stot else 0,
    }


def disks():
    seen, out = set(), []
    real_fs = {"ext4", "ext3", "ext2", "vfat", "xfs", "btrfs", "f2fs", "exfat", "ntfs", "ntfs3", "fuseblk"}
    for line in (read("/proc/mounts", "") or "").splitlines():
        dev, mnt, fs = line.split()[:3]
        mnt = mnt.replace("\\040", " ")
        if fs not in real_fs or dev in seen or mnt.startswith(("/boot", "/snap")):
            continue
        seen.add(dev)
        try:
            st = os.statvfs(mnt)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        if total == 0:
            continue
        used = total - st.f_bfree * st.f_frsize
        out.append({"mount": mnt, "device": dev, "fs": fs, "total": total, "used": used,
                    "free": free, "used_pct": round(100 * used / (used + free), 1)})
    if not out:  # fallback, e.g. containers / overlayfs
        u = shutil.disk_usage("/")
        out.append({"mount": "/", "device": "root", "fs": "", "total": u.total, "used": u.used,
                    "free": u.free, "used_pct": round(100 * u.used / u.total, 1)})
    return out


THROTTLE_BITS = {
    0: "Under-voltage now", 1: "ARM frequency capped now", 2: "Throttled now",
    3: "Soft temperature limit now", 16: "Under-voltage occurred",
    17: "Frequency capping occurred", 18: "Throttling occurred",
    19: "Soft temperature limit occurred",
}


def throttled():
    out = vcgencmd("get_throttled")  # throttled=0x50000
    if not out or "=" not in out:
        return None
    value = int(out.split("=")[1], 16)
    return {"raw": hex(value), "now": [t for b, t in THROTTLE_BITS.items() if b < 16 and value >> b & 1],
            "past": [t for b, t in THROTTLE_BITS.items() if b >= 16 and value >> b & 1]}


def fan_rpm():
    for p in glob.glob("/sys/devices/platform/cooling_fan/hwmon/*/fan1_input") + \
             glob.glob("/sys/class/hwmon/hwmon*/fan1_input"):
        v = read(p)
        if v and v.isdigit():
            return int(v)
    return None


def wifi():
    lines = (read("/proc/net/wireless", "") or "").splitlines()[2:]
    for line in lines:
        p = line.split()
        if len(p) >= 4:
            return {"iface": p[0].rstrip(":"), "quality": float(p[2].rstrip(".")),
                    "signal_dbm": float(p[3].rstrip("."))}
    return None


def ip_addresses():
    out = run(["hostname", "-I"], timeout=3)
    if out:
        return out.split()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return [ip]
    except OSError:
        return []


def os_name():
    for line in (read("/etc/os-release", "") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip('"')
    return None


def cpu_freq():
    v = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    if v and v.isdigit():
        return int(v) // 1000
    out = vcgencmd("measure_clock", "arm")  # frequency(48)=1500000000
    if out and "=" in out:
        return int(out.split("=")[1]) // 1_000_000
    return None


def core_volts():
    out = vcgencmd("measure_volts", "core")  # volt=0.8600V
    m = re.search(r"([\d.]+)V", out or "")
    return float(m.group(1)) if m else None


def status(sampler):
    latest, history = sampler.snapshot()
    uptime = float((read("/proc/uptime", "0") or "0").split()[0])
    load = (read("/proc/loadavg", "0 0 0") or "0 0 0").split()[:3]
    model = (read("/proc/device-tree/model", "") or "").replace("\x00", "") or None
    return {
        "hostname": socket.gethostname(),
        "model": model,
        "os": os_name(),
        "kernel": os.uname().release,
        "ips": ip_addresses(),
        "uptime_s": int(uptime),
        "boot_time": int(time.time() - uptime),
        "load": [float(x) for x in load],
        "cpu_count": os.cpu_count(),
        "cpu_pct": latest.get("cpu"),
        "cores_pct": latest.get("cores", []),
        "cpu_freq_mhz": cpu_freq(),
        "core_volts": core_volts(),
        "temp_c": cpu_temp(),
        "fan_rpm": fan_rpm(),
        "throttled": throttled(),
        "memory": meminfo(),
        "disks": disks(),
        "disk_io": {"read_bps": round(latest.get("disk_r", 0)), "write_bps": round(latest.get("disk_w", 0))},
        "network": {"rx_bps": round(latest.get("net_rx", 0)), "tx_bps": round(latest.get("net_tx", 0)),
                    "wifi": wifi()},
        "history": history,
        "sample_seconds": SAMPLE_SECONDS,
        "now": int(time.time()),
    }


# ---------------------------------------------------------------- events

DB_LOCK = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        type TEXT NOT NULL,
        ts REAL NOT NULL,
        source TEXT,
        note TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS events_type_ts ON events(type, ts)")
    return conn


def record_event(etype, source=None, note=None, ts=None):
    ts = ts or time.time()
    with DB_LOCK, db() as conn:
        if DEBOUNCE > 0:
            row = conn.execute("SELECT MAX(ts) FROM events WHERE type=?", (etype,)).fetchone()
            if row[0] and ts - row[0] < DEBOUNCE:
                return {"recorded": False, "reason": f"debounced ({DEBOUNCE}s)"}
        cur = conn.execute("INSERT INTO events(type, ts, source, note) VALUES (?,?,?,?)",
                           (etype, ts, (source or "")[:64], (note or "")[:200]))
        return {"recorded": True, "id": cur.lastrowid, "ts": ts}


def events_summary(days):
    days = max(1, min(days, 365))
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=days - 1)
    week_start = today - timedelta(days=6)
    with DB_LOCK, db() as conn:
        rows = conn.execute("SELECT type, ts, source, note FROM events WHERE ts >= ? ORDER BY ts DESC",
                            (start.timestamp(),)).fetchall()
        totals = dict(conn.execute("SELECT type, COUNT(*) FROM events GROUP BY type").fetchall())
        last = dict(conn.execute("SELECT type, MAX(ts) FROM events GROUP BY type").fetchall())
    out = {}
    for etype, label in EVENT_TYPES.items():
        per_day = {(start + timedelta(days=i)).strftime("%Y-%m-%d"): 0 for i in range(days)}
        recent, today_n, week_n = [], 0, 0
        for t, ts, source, note in rows:
            if t != etype:
                continue
            d = datetime.fromtimestamp(ts)
            key = d.strftime("%Y-%m-%d")
            if key in per_day:
                per_day[key] += 1
            if d >= today:
                today_n += 1
            if d >= week_start:
                week_n += 1
            if len(recent) < 25:
                recent.append({"ts": int(ts), "source": source, "note": note})
        out[etype] = {
            "label": label, "today": today_n, "week": week_n,
            "period": sum(per_day.values()), "all_time": totals.get(etype, 0),
            "last_ts": int(last[etype]) if last.get(etype) else None,
            "per_day": [{"date": k, "count": v} for k, v in per_day.items()],
            "recent": recent,
        }
    return {"days": days, "types": out}


# ---------------------------------------------------------------- updates

APT_HISTORY = "/var/log/apt/history.log"
PKG_RE = re.compile(r"([^\s,()]+?)(?::[a-z0-9]+)? \(([^)]*)\)")


def parse_pkgs(text, action):
    pkgs = []
    for name, vers in PKG_RE.findall(text):
        parts = [p.strip() for p in vers.split(",")]
        automatic = "automatic" in parts
        parts = [p for p in parts if p != "automatic"]
        if action == "upgrade" and len(parts) >= 2:
            pkgs.append({"name": name, "from": parts[0], "to": parts[1]})
        else:
            pkgs.append({"name": name, "to": parts[0] if parts else "", "automatic": automatic})
    return pkgs


def apt_history(limit=30):
    files = sorted(glob.glob(APT_HISTORY + ".*.gz"),
                   key=lambda p: int(re.search(r"\.(\d+)\.gz$", p).group(1)) if re.search(r"\.(\d+)\.gz$", p) else 0)
    texts = []
    for path in [APT_HISTORY, APT_HISTORY + ".1"] + files:
        try:
            if path.endswith(".gz"):
                with gzip.open(path, "rt", errors="replace") as f:
                    texts.append(f.read())
            else:
                with open(path, errors="replace") as f:
                    texts.append(f.read())
        except OSError:
            continue
    runs = []
    for text in texts:  # newest file first
        blocks = [b for b in text.strip().split("\n\n") if "Start-Date" in b]
        for block in reversed(blocks):  # newest block first
            entry = {"start": None, "end": None, "command": None, "by": None,
                     "install": [], "upgrade": [], "remove": [], "purge": []}
            for line in block.splitlines():
                key, _, val = line.partition(": ")
                key = key.strip()
                if key == "Start-Date":
                    entry["start"] = val.strip()
                elif key == "End-Date":
                    entry["end"] = val.strip()
                elif key == "Commandline":
                    entry["command"] = val.strip()
                elif key == "Requested-By":
                    entry["by"] = val.strip()
                elif key.lower() in ("install", "upgrade", "remove", "purge", "reinstall", "downgrade"):
                    k = key.lower()
                    k = "upgrade" if k in ("downgrade",) else ("install" if k == "reinstall" else k)
                    entry[k] += parse_pkgs(val, k)
            if not (entry["install"] or entry["upgrade"] or entry["remove"] or entry["purge"]):
                continue
            # unattended-upgrades writes blocks without a Commandline
            entry["unattended"] = entry["command"] is None or "unattended" in entry["command"]
            try:
                entry["ts"] = int(datetime.strptime(entry["start"], "%Y-%m-%d  %H:%M:%S").timestamp())
            except (TypeError, ValueError):
                entry["ts"] = None
            runs.append(entry)
            if len(runs) >= limit:
                return runs
    return runs


def last_apt_check():
    candidates = ["/var/lib/apt/periodic/update-success-stamp",
                  "/var/lib/apt/periodic/update-stamp",
                  "/var/cache/apt/pkgcache.bin"]
    for p in candidates:
        try:
            return {"ts": int(os.path.getmtime(p)), "source": p}
        except OSError:
            continue
    lists = [f for f in glob.glob("/var/lib/apt/lists/*") if os.path.isfile(f) and "lock" not in f]
    if lists:
        return {"ts": int(max(os.path.getmtime(f) for f in lists)), "source": "/var/lib/apt/lists"}
    return {"ts": None, "source": None}


_pending_cache = {"t": 0, "data": None}


def pending_upgrades():
    if _pending_cache["data"] is not None and time.time() - _pending_cache["t"] < 600:
        return _pending_cache["data"]
    out = run(["apt", "list", "--upgradable"], timeout=60)
    pkgs = []
    if out is not None:
        # name/origin version arch [upgradable from: old]
        for line in out.splitlines():
            m = re.match(r"^([^/\s]+)/(\S+) (\S+) \S+ \[upgradable from: ([^\]]+)\]", line)
            if m:
                pkgs.append({"name": m.group(1), "origin": m.group(2), "to": m.group(3),
                             "from": m.group(4), "security": "security" in m.group(2)})
    data = {"available": out is not None, "packages": pkgs}
    _pending_cache.update(t=time.time(), data=data)
    return data


def updates():
    reboot_pkgs = read("/var/run/reboot-required.pkgs", "") or ""
    runs = apt_history()
    return {
        "last_check": last_apt_check(),
        "last_install": runs[0] if runs else None,
        "history": runs,
        "pending": pending_upgrades(),
        "reboot_required": os.path.exists("/var/run/reboot-required"),
        "reboot_packages": [p for p in reboot_pkgs.splitlines() if p],
        "history_available": os.path.exists(APT_HISTORY),
    }


# ---------------------------------------------------------------- http

SAMPLER = Sampler()


class Handler(BaseHTTPRequestHandler):
    server_version = "PiDash/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("DASH_VERBOSE"):
            super().log_message(fmt, *args)

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self.send_json({"error": "not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                return self.send_file(os.path.join(STATIC, "index.html"), "text/html; charset=utf-8")
            if url.path == "/manifest.webmanifest":
                return self.send_file(os.path.join(STATIC, "manifest.webmanifest"), "application/manifest+json")
            if url.path == "/api/status":
                return self.send_json(status(SAMPLER))
            if url.path == "/api/events":
                return self.send_json(events_summary(int(q.get("days", ["30"])[0])))
            if url.path == "/api/updates":
                if "refresh" in q:
                    _pending_cache["data"] = None
                return self.send_json(updates())
            if url.path == "/api/health":
                return self.send_json({"ok": True})
        except Exception as exc:
            return self.send_json({"error": str(exc)}, 500)
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        m = re.fullmatch(r"/api/events/([a-z_]+)", url.path)
        if not m:
            return self.send_json({"error": "not found"}, 404)
        if not TOKEN:
            return self.send_json({"error": "DASH_TOKEN is not set on the server"}, 503)
        given = self.headers.get("X-Token") or q.get("token", [""])[0]
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            given = auth[7:]
        if given != TOKEN:
            return self.send_json({"error": "bad token"}, 401)
        etype = m.group(1)
        if etype not in EVENT_TYPES:
            return self.send_json({"error": f"unknown type, use one of {list(EVENT_TYPES)}"}, 400)
        payload = {}
        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= 4096:
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        source = payload.get("source") or q.get("source", [None])[0]
        note = payload.get("note") or q.get("note", [None])[0]
        self.send_json(record_event(etype, str(source) if source else None, str(note) if note else None))


def main():
    db().close()
    threading.Thread(target=SAMPLER.loop, daemon=True).start()
    if not TOKEN:
        print("WARNING: DASH_TOKEN not set - event recording is disabled", flush=True)
    print(f"Pi dashboard on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
