#!/usr/bin/env python3
"""
4Runner maintenance notifier for the Raspberry Pi dashboard.

What it does
  * Counts miles from the OBD speed reading (corrected for tire size) and keeps
    a local odometer that survives reboots and no-internet stretches.
  * Pulls the service schedule + log from your private GitHub data repo
    whenever there's internet, and caches them so reminders work offline.
  * Pushes the Pi's odometer back to GitHub so the web dashboard stays current.
  * Accepts manual odometer corrections you make on the dashboard.
  * At startup: shows every service that is overdue or due within 1,000 mi
    (or 30 days) for ~15 s.
  * While driving: when a service crosses 1000 / 500 / 100 / 20 miles left,
    shows a banner for ~8 s and plays a ding. Each warning fires once.

Runs as its own small always-on-top window, so it sits on top of whatever
dashboard UI you already have.

Usage
  python3 maintenance_notifier.py                # normal run (needs OBD adapter)
  python3 maintenance_notifier.py --simulate 35  # fake 35 mph, for bench testing
  python3 maintenance_notifier.py --status       # print what's due and exit
"""
import argparse, base64, bisect, json, math, os, queue, struct, subprocess
import sys, tempfile, threading, time, urllib.error, urllib.request, wave
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("RMX_CONFIG", "~/.config/4runner-maint/config.json")).expanduser()
DEFAULTS = {
    "github_owner": "", "github_repo": "4runner-data", "github_branch": "main", "github_token": "",
    "state_dir": "~/.local/share/4runner-maint",  # put this on a WRITABLE partition if the SD is read-only
    "tire_factor": 1.034,
    "thresholds_miles": [1000, 500, 100, 20],
    "thresholds_days": [30, 14, 3],
    "startup_popup_seconds": 15,
    "drive_banner_seconds": 8,
    "sync_minutes": 10,
    "push_every_miles": 1.0,
    "obd_port": None,          # None = auto-detect
    "sound": True,
    "sound_command": ["aplay", "-q"],
}

def utcnow():
    return datetime.now(timezone.utc)

def iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None

def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)

# ---------------------------------------------------------------- files
def atomic_write_json(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)

def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default

# ---------------------------------------------------------------- GitHub
class GitHub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.enabled = bool(cfg["github_owner"] and cfg["github_token"])

    def _url(self, path):
        c = self.cfg
        return f"https://api.github.com/repos/{c['github_owner']}/{c['github_repo']}/contents/{path}"

    def _req(self, method, url, body=None):
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None)
        req.add_header("Authorization", "Bearer " + self.cfg["github_token"])
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if body: req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())

    def read(self, path):
        j = self._req("GET", self._url(path) + f"?ref={self.cfg['github_branch']}")
        return json.loads(base64.b64decode(j["content"])), j["sha"]

    def write(self, path, data, sha, message):
        body = {"message": message, "branch": self.cfg["github_branch"],
                "content": base64.b64encode((json.dumps(data, indent=2) + "\n").encode()).decode()}
        if sha: body["sha"] = sha
        return self._req("PUT", self._url(path), body)["content"]["sha"]

# ---------------------------------------------------------------- odometer
class Odometer:
    """
    measured  = total miles this Pi has ever counted (only goes up)
    calib     = {"miles": real odometer, "measured": measured at that moment, "ts": iso}
    odometer  = calib.miles + (measured - calib.measured)
    A per-minute log of (ts, measured) lets us apply a manual reading that was
    entered on the dashboard at some earlier time.
    """
    def __init__(self, state_dir):
        self.path = Path(state_dir) / "odometer_state.json"
        self.log_path = Path(state_dir) / "measured_log.json"
        s = read_json(self.path, {})
        self.measured = s.get("measured", 0.0)
        self.calib = s.get("calib")  # may be None until first sync / manual entry
        self.last_pushed = s.get("last_pushed", None)
        self.trail = read_json(self.log_path, [])  # [[epoch, measured], ...]
        self.lock = threading.Lock()
        self._last_save = 0

    @property
    def miles(self):
        if not self.calib: return None
        return self.calib["miles"] + (self.measured - self.calib["measured"])

    def add(self, miles):
        with self.lock:
            self.measured += miles
            now = time.time()
            if not self.trail or now - self.trail[-1][0] >= 60:
                self.trail.append([now, self.measured])
                cutoff = now - 90 * 86400
                while self.trail and self.trail[0][0] < cutoff: self.trail.pop(0)
            if now - self._last_save > 30: self.save()

    def measured_at(self, epoch):
        if not self.trail: return self.measured
        i = bisect.bisect_right([t for t, _ in self.trail], epoch)
        return self.trail[i - 1][1] if i > 0 else self.trail[0][1]

    def apply_reading(self, miles, ts_iso):
        with self.lock:
            ep = parse_iso(ts_iso).timestamp()
            self.calib = {"miles": float(miles), "measured": self.measured_at(ep), "ts": ts_iso}
            self.save()

    def save(self):
        atomic_write_json(self.path, {"measured": self.measured, "calib": self.calib, "last_pushed": self.last_pushed})
        atomic_write_json(self.log_path, self.trail)
        self._last_save = time.time()

# ---------------------------------------------------------------- due logic (mirrors index.html)
def add_months(d, m):
    y, mo = divmod(d.month - 1 + m, 12)
    y += d.year; mo += 1
    for day in (d.day, 30, 29, 28):
        try: return date(y, mo, day)
        except ValueError: pass

def _tread_due(s, entries, odo, today):
    """Tire replacement estimated from logged tread depths (tread_32) since the last tire install."""
    installs = sorted([e for e in entries if s["id"] in (e.get("services") or []) and e.get("miles") is not None],
                      key=lambda e: e["miles"], reverse=True)
    since = installs[0]["miles"] if installs else -1
    rd = sorted([e for e in entries if e.get("tread_32") is not None and e.get("miles") is not None and e["miles"] >= since],
                key=lambda e: e["miles"])
    d = {"id": s["id"], "name": s["name"], "miles_left": None, "due_miles": None, "days_left": None, "known": bool(installs or rd)}
    if installs and installs[0].get("date") and s.get("interval_months"):
        dd = add_months(date.fromisoformat(installs[0]["date"]), s["interval_months"])
        d["days_left"] = (dd - today).days; d["due_date"] = dd.isoformat()
    if rd:
        cur = rd[-1]; rate = s.get("default_miles_per_32", 5000)
        if len(rd) >= 2:
            dt, dm = rd[0]["tread_32"] - cur["tread_32"], cur["miles"] - rd[0]["miles"]
            if dt > 0 and dm > 0: rate = dm / dt
        d["due_miles"] = round(cur["miles"] + (cur["tread_32"] - s.get("replace_at_32", 4)) * rate)
        if odo is not None: d["miles_left"] = d["due_miles"] - odo
    return d

def compute_due(schedule, entries, odo):
    out = []
    today = date.today()
    for s in schedule.get("services", []):
        if s.get("tread_based"):
            out.append(_tread_due(s, entries, odo, today)); continue
        es = [e for e in entries if s["id"] in (e.get("services") or [])]
        es.sort(key=lambda e: (e.get("miles") or 0, e.get("date") or ""), reverse=True)
        last = es[0] if es else None
        d = {"id": s["id"], "name": s["name"], "miles_left": None, "due_miles": None, "days_left": None}
        if last:
            if s.get("interval_miles") and last.get("miles") is not None and odo is not None:
                d["due_miles"] = last["miles"] + s["interval_miles"]
                d["miles_left"] = d["due_miles"] - odo
            if s.get("interval_months") and last.get("date"):
                dd = add_months(date.fromisoformat(last["date"]), s["interval_months"])
                d["days_left"] = (dd - today).days
                d["due_date"] = dd.isoformat()
        d["known"] = last is not None
        out.append(d)
    return out

def describe(d):
    parts = []
    ml, dl = d["miles_left"], d["days_left"]
    if ml is not None:
        parts.append(f"{-ml:,.0f} mi OVERDUE" if ml < 0 else f"{ml:,.0f} mi left")
    if dl is not None:
        parts.append(f"{-dl} days OVERDUE" if dl < 0 else f"{dl} days left")
    return " · ".join(parts)

def urgency(d):
    ml = d["miles_left"] if d["miles_left"] is not None else 1e9
    dl = d["days_left"] * 30 if d["days_left"] is not None else 1e9
    return min(ml, dl)

# ---------------------------------------------------------------- sound
def ensure_ding(state_dir):
    path = Path(state_dir) / "ding.wav"
    if path.exists(): return path
    rate, frames = 22050, []
    for freq, start, length in ((1318.5, 0.0, 0.9), (987.8, 0.18, 1.1)):   # E6 then B5: two-note chime
        frames.append((freq, int(start * rate), int(length * rate)))
    total = max(s + n for _, s, n in frames)
    buf = [0.0] * total
    for freq, s, n in frames:
        for i in range(n):
            t = i / rate
            buf[s + i] += 0.45 * math.exp(-4.0 * t) * (math.sin(2 * math.pi * freq * t) + 0.3 * math.sin(4 * math.pi * freq * t))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, x)) * 30000)) for x in buf))
    return path

def play(cfg, wav):
    if not cfg["sound"]: return
    try:
        subprocess.Popen(list(cfg["sound_command"]) + [str(wav)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("sound failed:", e)

# ---------------------------------------------------------------- OBD speed
def obd_thread(cfg, odo, simulate_mph, stop):
    if simulate_mph is not None:
        log(f"Simulating {simulate_mph} mph")
        while not stop.is_set():
            odo.add(simulate_mph * cfg["tire_factor"] / 3600.0)
            time.sleep(1)
        return
    try:
        import obd  # pip install obd
    except ImportError:
        log("python-OBD not installed; mileage tracking disabled (pip install obd)")
        return
    conn = None
    last_t = None
    while not stop.is_set():
        try:
            if conn is None or not conn.is_connected():
                conn = obd.OBD(cfg["obd_port"], fast=False, timeout=5)
                if not conn.is_connected():
                    conn = None; time.sleep(5); continue
                log("OBD connected:", conn.protocol_name())
            r = conn.query(obd.commands.SPEED)
            now = time.monotonic()
            if not r.is_null():
                mph = r.value.to("mph").magnitude
                if last_t is not None and now - last_t < 5:   # skip gaps (engine off, dropouts)
                    odo.add(mph * cfg["tire_factor"] * (now - last_t) / 3600.0)
                last_t = now
            else:
                last_t = None
        except Exception as e:
            log("OBD error:", e); conn = None; last_t = None; time.sleep(3)
        time.sleep(0.5)

# ---------------------------------------------------------------- sync
class Sync:
    FILES = {"schedule": "data/schedule.json", "log": "data/service_log.json", "odometer": "data/odometer.json"}

    def __init__(self, cfg, odo, state_dir):
        self.cfg, self.odo, self.gh = cfg, odo, GitHub(cfg)
        self.cache_path = Path(state_dir) / "cache.json"
        self.cache = read_json(self.cache_path, {})
        self.lock = threading.Lock()

    def data(self):
        with self.lock:
            return self.cache.get("schedule", {}), (self.cache.get("log") or {}).get("entries", [])

    def pull(self):
        if not self.gh.enabled: return False
        try:
            got = {k: self.gh.read(p) for k, p in self.FILES.items()}
        except Exception as e:
            log("pull failed (offline?):", e); return False
        with self.lock:
            for k, (data, sha) in got.items():
                self.cache[k] = data; self.cache[k + "_sha"] = sha
            atomic_write_json(self.cache_path, self.cache)
        remote = got["odometer"][0]
        # Adopt a manual reading made on the dashboard (or the very first reading).
        c = self.odo.calib
        if remote.get("miles") is not None and (c is None or (remote.get("source") == "manual" and remote.get("updated", "") > c["ts"])):
            log(f"Calibrating odometer to {remote['miles']} (entered {remote.get('updated')})")
            self.odo.apply_reading(remote["miles"], remote.get("updated") or iso(utcnow()))
        return True

    def push_odometer(self, force=False):
        if not self.gh.enabled or self.odo.miles is None: return
        miles = round(self.odo.miles, 1)
        if not force and self.odo.last_pushed is not None and miles - self.odo.last_pushed < self.cfg["push_every_miles"]:
            return
        for attempt in range(2):
            try:
                remote, sha = self.gh.read(self.FILES["odometer"])
                if remote.get("source") == "manual" and self.odo.calib and remote.get("updated", "") > self.odo.calib["ts"]:
                    self.odo.apply_reading(remote["miles"], remote["updated"]); miles = round(self.odo.miles, 1)
                self.gh.write(self.FILES["odometer"], {"miles": miles, "updated": iso(utcnow()), "source": "pi"}, sha, f"Pi odometer {miles}")
                self.odo.last_pushed = miles; self.odo.save()
                log("pushed odometer", miles); return
            except urllib.error.HTTPError as e:
                if e.code in (409, 422) and attempt == 0: continue
                log("push failed:", e); return
            except Exception as e:
                log("push failed (offline?):", e); return

def sync_thread(sync, stop, wake):
    while not stop.is_set():
        sync.pull()
        sync.push_odometer()
        wake.wait(sync.cfg["sync_minutes"] * 60); wake.clear()

# ---------------------------------------------------------------- UI
class Notifier:
    def __init__(self, cfg, odo, sync, state_dir):
        import tkinter as tk
        self.tk = tk
        self.cfg, self.odo, self.sync = cfg, odo, sync
        self.ann_path = Path(state_dir) / "announced.json"
        self.announced = read_json(self.ann_path, {})   # {"oil@199273": [1000, 500], ...}
        self.wav = ensure_ding(state_dir)
        self.root = tk.Tk(); self.root.withdraw()
        self.win = None
        self.q = queue.Queue()

    # --- threshold bookkeeping
    def _key(self, d): return f"{d['id']}@{d['due_miles'] or d.get('due_date')}"

    def crossed(self, d):
        """Return the tightest newly crossed threshold (miles or days), or None."""
        key = self._key(d); done = set(self.announced.get(key, []))
        hit = None
        if d["miles_left"] is not None:
            for t in sorted(self.cfg["thresholds_miles"], reverse=True):
                if d["miles_left"] <= t and f"m{t}" not in done: hit = ("m", t)
        if d["days_left"] is not None:
            for t in sorted(self.cfg["thresholds_days"], reverse=True):
                if d["days_left"] <= t and f"d{t}" not in done: hit = hit or ("d", t)
        return hit

    def mark_all_crossed(self, d):
        key = self._key(d); done = set(self.announced.get(key, []))
        if d["miles_left"] is not None:
            done |= {f"m{t}" for t in self.cfg["thresholds_miles"] if d["miles_left"] <= t}
        if d["days_left"] is not None:
            done |= {f"d{t}" for t in self.cfg["thresholds_days"] if d["days_left"] <= t}
        self.announced[key] = sorted(done)
        atomic_write_json(self.ann_path, self.announced)

    def current(self):
        schedule, entries = self.sync.data()
        return compute_due(schedule, entries, self.odo.miles)

    # --- startup summary
    def startup(self):
        ds = [d for d in self.current() if d["known"] and (
              (d["miles_left"] is not None and d["miles_left"] <= max(self.cfg["thresholds_miles"])) or
              (d["days_left"] is not None and d["days_left"] <= max(self.cfg["thresholds_days"])))]
        ds.sort(key=urgency)
        for d in ds: self.mark_all_crossed(d)   # don't re-announce these as banners right away
        if ds:
            play(self.cfg, self.wav)
            lines = [(d["name"], describe(d), (d["miles_left"] or 0) < 0 or (d["days_left"] or 0) < 0) for d in ds[:6]]
            if len(ds) > 6: lines.append((f"+ {len(ds) - 6} more on the dashboard", "", False))
            self.show("Maintenance due", lines, self.cfg["startup_popup_seconds"], full=True)

    # --- while driving
    def tick(self):
        for d in sorted(self.current(), key=urgency):
            if not d["known"]: continue
            hit = self.crossed(d)
            if hit:
                self.mark_all_crossed(d)
                play(self.cfg, self.wav)
                overdue = (d["miles_left"] or 0) < 0
                self.show(d["name"], [(describe(d), "", overdue)], self.cfg["drive_banner_seconds"], full=False)
                break   # one banner at a time; the next one fires on the next tick
        self.root.after(30_000, self.tick)

    # --- window
    def show(self, title, lines, seconds, full):
        tk = self.tk
        if self.win is not None:
            try: self.win.destroy()
            except Exception: pass
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w = tk.Toplevel(self.root); self.win = w
        w.overrideredirect(True); w.attributes("-topmost", True); w.configure(bg="#14130f")
        if full: w.geometry(f"{int(sw*0.9)}x{int(sh*0.8)}+{int(sw*0.05)}+{int(sh*0.1)}")
        else:    w.geometry(f"{sw}x{max(120, int(sh*0.18))}+0+0")
        big = max(18, sh // 22); small = max(14, sh // 32)
        tk.Label(w, text="⚠ " + title, fg="#d9a441", bg="#14130f", font=("DejaVu Sans", big, "bold"), anchor="w").pack(fill="x", padx=20, pady=(14, 6))
        for name, detail, red in lines:
            fg = "#e5604d" if red else "#ece8dc"
            txt = f"{name}  —  {detail}" if detail else name
            tk.Label(w, text=txt, fg=fg, bg="#14130f", font=("DejaVu Sans", small), anchor="w", justify="left", wraplength=int(sw*0.85)).pack(fill="x", padx=24, pady=2)
        tk.Label(w, text="tap to dismiss", fg="#6d6a60", bg="#14130f", font=("DejaVu Sans", max(10, small - 4))).pack(side="bottom", pady=8)
        w.bind("<Button-1>", lambda e: w.destroy())
        for child in w.winfo_children(): child.bind("<Button-1>", lambda e: w.destroy())
        w.after(int(seconds * 1000), lambda: w.winfo_exists() and w.destroy())

    def run(self):
        self.root.after(3000, self.startup)
        self.root.after(60_000, self.tick)
        self.root.mainloop()

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulate", type=float, metavar="MPH", help="fake vehicle speed instead of OBD")
    ap.add_argument("--status", action="store_true", help="sync, print what's due, exit")
    args = ap.parse_args()

    cfg = {**DEFAULTS, **read_json(CONFIG_PATH, {})}
    state_dir = Path(cfg["state_dir"]).expanduser(); state_dir.mkdir(parents=True, exist_ok=True)
    odo = Odometer(state_dir)
    sync = Sync(cfg, odo, state_dir)
    if not sync.gh.enabled: log(f"No GitHub token in {CONFIG_PATH}; running from local cache only")
    sync.pull()

    if args.status:
        schedule, entries = sync.data()
        print(f"Odometer: {odo.miles:,.1f}" if odo.miles is not None else "Odometer: unknown (enter one on the dashboard)")
        for d in sorted(compute_due(schedule, entries, odo.miles), key=urgency):
            print(f"  {d['name']:<55} {describe(d) if d['known'] else 'not logged'}")
        return

    stop, wake = threading.Event(), threading.Event()
    threading.Thread(target=obd_thread, args=(cfg, odo, args.simulate, stop), daemon=True).start()
    threading.Thread(target=sync_thread, args=(sync, stop, wake), daemon=True).start()
    try:
        Notifier(cfg, odo, sync, state_dir).run()
    finally:
        stop.set(); odo.save()
        sync.push_odometer(force=True)

if __name__ == "__main__":
    main()
