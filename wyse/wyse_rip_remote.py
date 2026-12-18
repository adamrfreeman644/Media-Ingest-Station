"""Read-only Rip Node dashboard adapter over MIS's existing cached drive scanner."""
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import threading
import time

LETTERS = "ABCD"
ACTIVE = frozenset(("queued", "starting", "running", "ripping", "reading",
                    "scanning", "verifying", "cancelling", "processing", "initialising"))

def number(x, minimum=0, maximum=None):
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return x if math.isfinite(x) and x >= minimum and (maximum is None or x <= maximum) else None

def mount_points(proc=Path("/proc")):
    def unescape(s):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), s)
    return {unescape(line.split()[4]) for line in
            (proc / "self/mountinfo").read_text().splitlines() if len(line.split()) >= 6}

class Metrics:
    def __init__(self, stage, proc=Path("/proc"), clock=time.monotonic):
        self.stage = Path(stage)
        self.proc = Path(proc)
        self.clock = clock
        self.lock = threading.Lock()
        self.sample = None
        self.counter = None
        self.last = None

    def _read(self):
        cpu = ram = uptime = None
        storage = {"free_bytes": None, "total_bytes": None, "ok": False}
        try:
            line = (self.proc / "stat").read_text().splitlines()[0].split()
            if line[0] == "cpu":
                data = [int(x) for x in line[1:9]]
                counters = (sum(data), data[3] + data[4])
                if self.counter:
                    ticks, idle = (v - p for v, p in zip(counters, self.counter))
                    if ticks > 0 and 0 <= idle <= ticks:
                        cpu = round(100 * (ticks - idle) / ticks, 1)
                    elif ticks == 0 and self.sample:
                        cpu = self.sample["cpu_percent"]
                self.counter = counters
        except (OSError, IndexError, ValueError):
            pass
        try:
            mem = {part[0].rstrip(":"): int(part[1]) for l in
                   (self.proc / "meminfo").read_text().splitlines()
                   if len(part := l.split()) >= 2 and part[1].isdigit()}
            total, available = mem["MemTotal"], mem["MemAvailable"]
            if total > 0 and 0 <= available <= total:
                ram = round(100 * (total - available) / total, 1)
        except (OSError, IndexError, ValueError, KeyError):
            pass
        try:
            uptime = number(float((self.proc / "uptime").read_text().split()[0]))
            if uptime is not None:
                uptime = int(uptime)
        except (OSError, IndexError, ValueError):
            pass
        try:
            if str(self.stage) in mount_points(self.proc):
                s = os.statvfs(self.stage)
                storage = {"free_bytes": s.f_bavail * s.f_frsize,
                           "total_bytes": s.f_blocks * s.f_frsize, "ok": True}
        except OSError:
            pass
        return {"uptime_seconds": uptime, "cpu_percent": cpu, "memory_percent": ram,
                "storage": storage}

    def get(self):
        now = self.clock()
        # Serve the last genuine reading rather than make multiple requests wait on storage.
        if not self.lock.acquire(blocking=False):
            return self.sample or {"uptime_seconds": None, "cpu_percent": None,
                "memory_percent": None, "storage": {"free_bytes": None, "total_bytes": None, "ok": False}}
        try:
            if self.last is None or now - self.last >= 4:
                self.sample = self._read()
                self.last = now
            return self.sample
        finally:
            self.lock.release()

class Dashboard:
    def __init__(self, status, metric_source, monotonic=time.monotonic, active_states=ACTIVE):
        self.status = status
        self.metrics = metric_source
        self.clock = monotonic
        self.active_states = set(active_states) | ACTIVE
        self.samples = {}
        self.lock = threading.Lock()

    def get(self):
        # MIS owns polling and MakeMKV. This handler never probes or mutates a drive.
        state = self.status()
        metrics = self.metrics.get()
        failure = bool(state.get("error"))
        raw = {d["name"]: d for d in list(state.get("drives") or []) if
               isinstance(d, dict) and d.get("name") in tuple(LETTERS)}
        now = self.clock()
        drives, jobs, active_ids = [], [], set()
        with self.lock:
            for letter in LETTERS:
                d = raw.get(letter) or {}
                media = d.get("media") or {}
                j = d.get("active_job") or {}
                jstate = str(j.get("state") or "").lower()
                active = bool(j.get("id")) and jstate in self.active_states
                progress = number(j.get("progress"), maximum=100)
                output = number(j.get("output_bytes"))
                rate = None
                if active:
                    key = (letter, str(j["id"]))
                    active_ids.add(key)
                    prev = self.samples.get(key)
                    if output is not None and not failure:
                        if prev is None or output < prev[1]:
                            self.samples[key] = (now, output, None, None)
                        else:
                            stamp, old, last_rate, last_growth = prev
                            elapsed = now - stamp
                            if output > old and elapsed >= 1:
                                rate = round((output - old) / elapsed)
                                self.samples[key] = (now, output, rate, now)
                            elif last_growth is not None and now - last_growth <= 12:
                                rate = last_rate
                device = d.get("device")
                phase = ("unknown" if failure else "offline" if not d.get("exists")
                         else jstate if active else "disc-ready" if media.get("present") else "idle")
                item = {"id": letter, "label": letter, "state": phase,
                        "title": j.get("title") if active else None,
                        "year": j.get("year") if active else None,
                        "progress": progress if active and not failure else None,
                        "eta_seconds": None, "read_speed": rate, "device": device}
                drives.append(item)
                if active and not failure:
                    jobs.append({"id": str(j["id"]), "drive": letter, "state": jstate,
                                 "title": item["title"], "year": item["year"], "progress": progress,
                                 "eta_seconds": None, "read_speed": rate})
            self.samples = {k:v for k,v in self.samples.items() if k in active_ids and not failure}
        availability = "degraded" if failure or not metrics["storage"]["ok"] else "online"
        if not raw and not failure:
            availability = "initializing"
        return {"status": availability, "updated_at": datetime.now(timezone.utc).isoformat(),
                **metrics, "drives": drives, "jobs": jobs}

def install(app, get_status, stage, optical=None):
    """Install only explicit dashboard routes below the existing MIS auth middleware."""
    from fastapi import HTTPException, Request
    from urllib.parse import urlsplit
    dash = Dashboard(get_status, Metrics(stage),
                     active_states=getattr(optical, "ACTIVE_STATES", ACTIVE))
    app.add_api_route("/api/rip-node/status", dash.get, methods=["GET"])
    if optical is None:
        return dash
    actions = {"eject": optical.eject, "close": optical.close, "cancel": optical.cancel_rip}

    def drive_action(slot: str, action: str, request: Request):
        supplied = urlsplit(request.headers.get("origin", ""))
        base = urlsplit(str(request.base_url))
        if (supplied.scheme, supplied.netloc) != (base.scheme, base.netloc):
            raise HTTPException(403, "A same-origin browser request is required")
        if len(slot) != 1 or slot not in LETTERS or action not in actions:
            raise HTTPException(404, "Unknown drive or action")
        current = get_status()
        if current.get("error") or not any(d.get("name") == slot and d.get("exists") for d in
                   current.get("drives", []) if isinstance(d, dict)):
            raise HTTPException(409, "Drive is not connected")
        return actions[action](slot, authorization=None)
    app.add_api_route("/api/rip-node/drives/{slot}/{action}", drive_action, methods=["POST"])
    return dash

def _overlay():
    from mis import app as mis
    from fastapi.responses import FileResponse
    ui = Path(__file__).with_name("dashboard.html")
    if not ui.is_file():
        raise RuntimeError("dashboard.html must be next to wyse_rip_remote.py")
    app = mis.app
    originals = [r for r in app.router.routes if getattr(r, "path", None) == "/"
                 and "GET" in (getattr(r, "methods", None) or set())]
    if len(originals) != 1:
        raise RuntimeError("Expected exactly one original MIS dashboard route")
    app.router.routes.remove(originals[0])
    def dashboard_page():
        return FileResponse(ui)
    app.add_api_route("/", dashboard_page, methods=["GET"], include_in_schema=False)
    install(app, lambda: mis.status, mis.STAGING, mis.optical)
    wizard_ui = Path(__file__).with_name("scan_wizard.html")
    if not wizard_ui.is_file():
        raise RuntimeError("scan_wizard.html must be next to wyse_rip_remote.py")
    scanners = [r for r in app.router.routes if getattr(r, "path", None) == "/scan"
                and "GET" in (getattr(r, "methods", None) or set())]
    if len(scanners) != 1:
        raise RuntimeError("Expected exactly one original MIS scanner route")
    app.router.routes.remove(scanners[0])
    def scanner_wizard():
        return FileResponse(wizard_ui, headers={"Cache-Control": "no-store"})
    app.add_api_route("/scan", scanner_wizard, methods=["GET"], include_in_schema=False)
    from wyse_rip_wizard import install_wizard
    install_wizard(app, mis)
    return app

if __name__ == "wyse_rip_remote":
    app = _overlay()

