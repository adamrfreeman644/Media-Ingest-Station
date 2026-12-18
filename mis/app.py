"""Media Ingest Station. The optical worker runs in this process."""

import asyncio
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mis.ingest import digest, import_rip, library_root, release_destination, safe_name, tracks, verified_copy

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("MIS_STATE", str(Path.home() / ".local/state/mis")))
STAGING = Path(os.environ.get("MIS_STAGING", "/mnt/ripping"))
MEDIA = Path(os.environ.get("MIS_MEDIA", "/mnt/media"))
PASSWORD = os.environ.get("MIS_PASSWORD", "")
os.environ["RIP_NODE_OUTPUT"] = str(STAGING / "optical")
os.environ["RIP_NODE_DRIVE_MAP"] = str(STATE / "drives.json")
os.environ["RIP_NODE_TOKEN"] = ""
os.environ["RIP_NODE_SETTINGS"] = str(STATE / "optical-settings.json")
os.environ["RIP_NODE_MIN_TITLE"] = "30"
from mis import optical
from mis.barcode import barcode_candidates, normalize_code


status = {"drives": [], "error": ""}
seen = set()
active = {}
control_lock = threading.RLock()


def db():
    return closing(sqlite3.connect(STATE / "mis.sqlite3", timeout=15))


def query(sql, args=(), *, write=False):
    with db() as conn, conn:
        conn.row_factory = sqlite3.Row
        result = conn.execute(sql, args)
        return result.lastrowid if write else [dict(row) for row in result.fetchall()]


def init():
    if not PASSWORD or PASSWORD == "replace-with-a-strong-password":
        raise RuntimeError("Set MIS_PASSWORD before starting MIS.")
    STATE.mkdir(parents=True, exist_ok=True)
    with db() as conn, conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS releases (
          id TEXT PRIMARY KEY, body TEXT NOT NULL, next_disc INTEGER NOT NULL,
          armed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY, release TEXT NOT NULL, disc INTEGER NOT NULL,
          state TEXT NOT NULL, detail TEXT NOT NULL, folder TEXT
        );
        CREATE TABLE IF NOT EXISTS assignments (
          job TEXT NOT NULL, track TEXT NOT NULL, PRIMARY KEY(job, track)
        );
        """)
        if "drive_port" not in {row[1] for row in conn.execute("PRAGMA table_info(releases)")}:
            conn.execute("ALTER TABLE releases ADD COLUMN drive_port TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS active_port ON releases(drive_port) WHERE armed=1")
        conn.execute("UPDATE releases SET armed=0")
        conn.execute("UPDATE jobs SET state='review', detail='Interrupted. Check staged files.' WHERE state='ripping'")


class Release(BaseModel):
    barcode: str | None = Field(default=None, pattern=r"^(?:[0-9]{6,14}|[0-9]{9}X)$")
    photos: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    manual: bool = False
    title: str = Field(min_length=1, max_length=150)
    media_type: str = Field(pattern="^(movie|tv|music|audiobook|other)$")
    creator: str = Field(default="", max_length=150)
    narrator: str = Field(default="", max_length=150)
    year: int | None = Field(default=None, ge=1880, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    runtime: int | None = Field(default=None, ge=1, le=900)
    first_disc: int | None = Field(default=None, ge=1, le=999)
    disc_count: int = Field(default=1, ge=1, le=999)
    drive_slot: str | None = Field(default=None, pattern="^[A-Z][A-Z0-9]{0,7}$")
    drive_port: str | None = Field(default=None, max_length=256)
    drive_action: str | None = Field(default=None, pattern="^(start|wait|edit)$")
    pending_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")


def optical_request(release, disc):
    # A single movie can use the title folder without a Disk 1 subfolder.
    optical_disc = None if (release["media_type"] == "movie"
                            and not release.get("first_disc") and release["disc_count"] == 1) else disc
    return optical.RipRequest(
        title=release["title"], year=release.get("year"), season=release.get("season"),
        disc=optical_disc, barcode=release.get("barcode"), media_type=release["media_type"],
        creator=release.get("creator") or None, narrator=release.get("narrator") or None,
        auto_eject=os.getenv("MIS_AUTO_EJECT", "1") != "0",
    )


def validate_release(release):
    if release.barcode and not normalize_code(release.barcode):
        raise HTTPException(422, "Enter a retail barcode or a valid ISBN-10/13.")
    release.title = release.title.strip()
    release.creator = release.creator.strip()
    release.narrator = release.narrator.strip()
    try:
        safe_name(release.title)
        if release.media_type in {"music", "audiobook"}:
            if not release.creator:
                raise ValueError("Enter the album artist or author.")
            safe_name(release.creator)
        if release.media_type == "audiobook" and release.narrator:
            safe_name(release.narrator)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if release.media_type == "tv" and release.season is None:
        raise HTTPException(422, "Enter the season number.")
    first = release.first_disc or 1
    if first + release.disc_count - 1 > 999:
        raise HTTPException(422, "Disc numbering exceeds the supported range.")
    return first


def selected_release(port=None):
    rows = query("SELECT * FROM releases WHERE armed=1 AND drive_port IS ? LIMIT 1", (port,))
    return rows[0] if rows else None


OPERATOR_MAP = Path("/etc/mis-drives.json")


def configured_ports():
    if not OPERATOR_MAP.exists():
        return {}
    mapped = json.loads(OPERATOR_MAP.read_text())
    if not isinstance(mapped, dict) or any(
        name not in {"A", "B", "C", "D"} or not isinstance(device, str)
        or Path(device).parent not in {Path("/dev/disk/by-path"), Path("/dev/disk/by-id")}
        for name, device in mapped.items()
    ) or len(set(mapped.values())) != len(mapped):
        raise ValueError("Invalid /etc/mis-drives.json; refusing automatic bay assignment")
    return mapped


def configured_control_ports():
    """Only the operator-approved persistent USB port can receive a command."""
    return {slot: path for slot, path in configured_ports().items()
            if re.fullmatch(r"/dev/disk/by-path/[a-zA-Z0-9_:+.\-]+", path)}


def verified_drive(slot, port):
    expected = configured_control_ports().get(slot)
    if not expected or port != expected or optical.get_device(slot) != expected:
        raise HTTPException(409, "Drive mapping changed or is not verified. Refresh before retrying.")
    if not optical.strict_device_matches(expected):
        raise HTTPException(409, "The configured optical drive is disconnected or changed.")
    drive = optical.get_drive_status(slot)
    if not drive.get("exists") or not optical.strict_device_matches(expected):
        raise HTTPException(409, "The configured optical drive is disconnected or changed.")
    return drive


def scan_drives():
    configured = configured_ports()
    ports = configured_control_ports()
    if configured or OPERATOR_MAP.exists():
        mapping = {slot: {"device": path, "id_path": None, "strict_port": slot in ports}
                   for slot, path in sorted(configured.items())}
    else:
        devices = optical.scan_optical_devices()
        detected = {item["device"] for item in devices}
        configured = os.environ.get("MIS_DRIVES", "").split()
        paths = configured or sorted(detected)
        mapping = {f"BAY{i}": {"device": p, "id_path": None}
                   for i, p in enumerate(paths, 1)}
    with optical.drive_map_lock:
        optical.DRIVE_MAP.clear()
        optical.DRIVE_MAP.update(mapping)
    drives = optical.drives(authorization=None)
    for drive in drives:
        drive["control_port"] = ports.get(drive["name"])
    return drives


def queue_record(row):
    body = json.loads(row["body"])
    show = {key: body.get(key) for key in ("title", "media_type", "year", "season", "creator",
                                          "narrator", "runtime", "barcode", "photos")}
    first = body.get("first_disc") or 1
    show.update(id=row["id"], first_disc=row["next_disc"],
                disc_count=max(1, first + body["disc_count"] - row["next_disc"]),
                manual=body.get("manual", False))
    return show


def media_state(drive):
    media = drive.get("media") or {}
    tray = media.get("tray") or drive.get("tray")
    if media.get("present") and tray == "disc":
        return "disc"
    if not media.get("present") and tray in {"open", "empty"}:
        return tray
    return "unknown"


def claim_job(drive, row, release):
    kind = release["media_type"]
    if not STAGING.is_dir() or not os.path.ismount(STAGING):
        raise OSError(f"Mount the staging disk at {STAGING}")
    if shutil.disk_usage(STAGING).free < int(os.getenv("MIS_MIN_FREE_GIB", "110")) * 1024**3:
        raise OSError("Staging is low on space")
    if row["next_disc"] > 999:
        raise ValueError("Disc numbering exceeds the supported range")
    flags = optical.get_udev_properties(optical.get_device(drive))
    audio = int(flags.get("ID_CDROM_MEDIA_TRACK_COUNT_AUDIO") or 0)
    data = int(flags.get("ID_CDROM_MEDIA_TRACK_COUNT_DATA") or 0)
    if audio and not data and kind not in {"music", "audiobook"}:
        raise ValueError("Audio CD detected. Select Music CD or Audiobook CD.")
    if data and not audio and kind in {"music", "audiobook"}:
        raise ValueError("Data/video disc detected. Select an appropriate release type.")
    request = optical_request(release, row["next_disc"])
    output = optical.RIP_ROOT / optical.build_output_name(request)
    if output.exists():
        raise FileExistsError(f"Staged output already exists: {output.name}")
    result = optical.start_rip(drive, request, authorization=None)["job"]
    job = optical.jobs[result["id"]]
    active[job.id] = job
    with db() as conn, conn:
        conn.execute("INSERT INTO jobs VALUES (?, ?, ?, 'ripping', '', ?)",
                     (job.id, row["id"], row["next_disc"], str(job.output_dir)))
        conn.execute("UPDATE releases SET next_disc=next_disc+1, armed=? WHERE id=?",
                     (int(row["next_disc"] < (release.get("first_disc") or 1) + release["disc_count"] - 1), row["id"]))


def finish_job(job):
    rows = query("SELECT j.*, r.body FROM jobs j JOIN releases r ON j.release=r.id WHERE j.id=?", (job.id,))
    if not rows:
        return
    row = rows[0]
    if job.state != "complete":
        detail = f"Ripping ended with state {job.state}. Check the staged files."
    else:
        try:
            detail = import_rip(MEDIA, job.output_dir, json.loads(row["body"]), row["disc"])
        except Exception as exc:
            detail = f"Import paused: {exc}"
    query("UPDATE jobs SET state=?, detail=? WHERE id=?",
          ("review" if detail else "added", detail or "Verified copy added to library", job.id), write=True)
    if not detail:
        try:
            clear_stage(job.output_dir)
        except OSError as exc:
            status["error"] = f"Imported, but could not clear staging: {exc}"


def clear_stage(folder):
    if os.getenv("MIS_CLEAR_IMPORTED") != "1":
        return
    root = (STAGING / "optical").resolve()
    if not folder.is_symlink() and folder.resolve().is_relative_to(root) and folder.resolve() != root:
        shutil.rmtree(folder)


def tick_drives():
    # Serialize polling with explicit commands, including tray commands.
    with control_lock:
        for key, job in list(active.items()):
            if job.state not in optical.ACTIVE_STATES and job.drive not in optical.drive_active_job:
                finish_job(job)
                active.pop(key, None)
        drives = scan_drives()
        status["drives"] = drives
        for drive in drives:
            slot = drive["name"]
            if media_state(drive) in {"empty", "open"}:
                seen.discard(slot)
                continue
            if media_state(drive) != "disc" or slot in seen or drive.get("active_job"):
                continue
            port = drive.get("control_port")
            row = (selected_release(port) if port else None) or selected_release()
            if not row:
                continue
            seen.add(slot)
            try:
                if port:
                    fresh = verified_drive(slot, port)
                    if media_state(fresh) != "disc" or fresh.get("active_job"):
                        continue
                claim_job(slot, row, json.loads(row["body"]))
                status["error"] = ""
            except Exception as exc:
                status["error"] = f"{slot}: {getattr(exc, 'detail', str(exc))}. Reinsert to retry."


async def watch_drives():
    while True:
        try:
            await asyncio.to_thread(tick_drives)
        except Exception as exc:
            status["error"] = str(exc)
        await asyncio.sleep(4)


@asynccontextmanager
async def lifespan(_):
    init()
    tasks = [asyncio.create_task(watch_drives())]
    if os.getenv("MIS_DISCORD_TOKEN"):
        from mis.discord_inbox import run
        tasks.append(asyncio.create_task(run(STATE, STAGING, MEDIA)))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="Media Ingest Station", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.middleware("http")
async def protect(request, call_next):
    import base64
    auth = request.headers.get("Authorization", "")
    expected = "Basic " + base64.b64encode(f"mis:{PASSWORD}".encode()).decode()
    if not PASSWORD or not secrets.compare_digest(auth.encode(), expected.encode()):
        return JSONResponse({"detail": "Sign in to MIS."}, 401, {"WWW-Authenticate": 'Basic realm="MIS"'})
    if request.method == "POST":
        from urllib.parse import urlsplit
        origin = urlsplit(request.headers.get("origin", ""))
        if origin.netloc and origin.netloc != request.headers.get("host"):
            return JSONResponse({"detail": "Cross-origin request blocked."}, 403)
    return await call_next(request)


@app.get("/")
def dashboard():
    return FileResponse(HERE / "static/dashboard.html")


@app.get("/scan")
def scanner():
    return FileResponse(HERE / "static/scan.html")


@app.get("/api/status")
def live_status():
    settings = {"kiosk": os.getenv("MIS_IMMICH_URL", ""), "camera": os.getenv("MIS_CAMERA_URL", "")}
    row = selected_release()
    armed = json.loads(row["body"]) if row else None
    pending = None
    if armed:
        first = armed.get("first_disc") or 1
        pending = {"title": armed["title"], "disc": row["next_disc"],
                   "remaining": max(0, first + armed["disc_count"] - row["next_disc"])}
    reviews = query("SELECT j.id,j.disc,j.detail,r.body FROM jobs j JOIN releases r ON j.release=r.id "
                    "WHERE j.state='review' ORDER BY j.rowid DESC LIMIT 20")
    for item in reviews:
        item["title"] = json.loads(item.pop("body"))["title"]
    recent = query("SELECT j.disc,j.detail,r.body FROM jobs j JOIN releases r ON j.release=r.id "
                   "WHERE j.state='added' ORDER BY j.rowid DESC LIMIT 3")
    drives = []
    for drive in status["drives"]:
        item = dict(drive)
        port = item.get("control_port")
        task = selected_release(port) if port else None
        if task:
            item["pending"] = queue_record(task)
        drives.append(item)
    return {**status, "drives": drives, **settings, "armed": armed["title"] if armed else None, "pending": pending,
            "reviews": reviews, "recent": [{"title": json.loads(item["body"])["title"],
                                            "disc": item["disc"]} for item in recent]}


@app.get("/api/barcode/{code}")
async def barcode(code: str):
    code = normalize_code(code)
    if not code:
        raise HTTPException(422, "Enter a retail barcode or a valid ISBN-10/13.")
    # Reuse only a title explicitly saved with this barcode.
    candidates = []
    for row in query("SELECT body FROM releases ORDER BY rowid DESC"):
        saved = json.loads(row["body"])
        if saved.get("barcode") != code:
            continue
        keys = ("title", "media_type", "year", "season", "creator", "narrator", "runtime",
                "first_disc", "disc_count", "release_date", "confidence")
        candidate = {key: saved[key] for key in keys if key in saved}
        candidate["source"] = "Saved on this station"
        if candidate not in candidates:
            candidates.append(candidate)
        if len(candidates) == 5:
            break
    if candidates:
        return candidates
    return await barcode_candidates(code)


@app.post("/api/photos")
async def photos(front: UploadFile = File(...), back: UploadFile = File(...)):
    token = uuid.uuid4().hex
    folder = STATE / "boxes" / token
    folder.mkdir(parents=True)
    evidence = {}
    for label, photo in (("front", front), ("back", back)):
        content = await photo.read(12 * 1024**2 + 1)
        if len(content) > 12 * 1024**2:
            raise HTTPException(413, "Each photo must be under 12 MB.")
        if content.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        elif content.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
        elif content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            suffix = ".webp"
        else:
            raise HTTPException(422, "Use JPEG, PNG or WebP box photos.")
        path = folder / (label + suffix)
        path.write_bytes(content)
        if shutil.which("tesseract"):
            try:
                result = await asyncio.to_thread(subprocess.run,
                    ["tesseract", str(path), "stdout"], capture_output=True, text=True, timeout=18)
                evidence[label] = result.stdout[:10000]
            except subprocess.TimeoutExpired:
                evidence[label] = ""
    (folder / "ocr.json").write_text(json.dumps(evidence))
    return {"id": token, "text": evidence}


@app.post("/api/release/preview")
def preview_release(release: Release):
    first = validate_release(release)
    if release.media_type == "other":
        return {"staging": None, "library": None}
    body = release.model_dump()
    staging = optical.RIP_ROOT / optical.build_output_name(optical_request(body, first))
    return {"staging": str(staging), "library": str(release_destination(MEDIA, body, first))}


@app.post("/api/release")
def arm(release: Release):
    first = validate_release(release)
    if not release.manual and (not release.barcode or not release.photos):
        raise HTTPException(422, "Scan the barcode and upload both box photos, or choose manual entry.")
    if release.photos and not (STATE / "boxes" / release.photos / "ocr.json").is_file():
        raise HTTPException(422, "The saved photos are unavailable. Upload both photos again.")
    target = (release.drive_slot, release.drive_port, release.drive_action)
    if any(target) and (not all(target) or release.media_type == "other"):
        raise HTTPException(422, "Select a drive action and a rippable release.")
    token = uuid.uuid4().hex
    with control_lock:
        row = None
        if all(target):
            slot, port, action = target
            drive = verified_drive(slot, port)
            state = media_state(drive)
            if selected_release():
                raise HTTPException(409, "Disarm the station-wide queue before selecting an individual drive.")
            row = selected_release(port)
            if action == "edit":
                if not row or row["id"] != release.pending_id:
                    raise HTTPException(409, "The pending request changed. Refresh before editing.")
                if state not in {"empty", "open"} and not drive.get("active_job"):
                    raise HTTPException(409, "Remove the disc before editing the waiting request.")
            elif row or drive.get("active_job"):
                raise HTTPException(409, "This drive is already waiting or ripping.")
            if action == "start" and (state != "disc" or slot in seen):
                raise HTTPException(409, "Insert a new disc or remove and reinsert the current one before starting.")
            if action == "wait" and state not in {"empty", "open"}:
                raise HTTPException(409, "Wait is only available for an empty drive. Use Start for a loaded disc.")
        armed = release.media_type != "other"
        if armed and not all(target) and query("SELECT id FROM releases WHERE armed=1 AND drive_port IS NOT NULL"):
            raise HTTPException(409, "Stop the per-drive queues before arming all drives.")
        payload = release.model_dump_json(exclude={"drive_slot", "drive_port", "drive_action", "pending_id"})
        with db() as conn, conn:
            if row:
                conn.execute("UPDATE releases SET armed=0 WHERE id=?", (row["id"],))
            elif armed and not all(target):
                conn.execute("UPDATE releases SET armed=0 WHERE drive_port IS NULL")
            conn.execute("INSERT INTO releases (id,body,next_disc,armed,drive_port) VALUES (?,?,?,?,?)",
                         (token, payload, first, int(armed), release.drive_port))
        if release.drive_action == "wait":
            seen.discard(release.drive_slot)
        if release.drive_action == "start":
            slot = release.drive_slot
            seen.add(slot)
            try:
                verified_drive(slot, release.drive_port)
                claim_job(slot, selected_release(release.drive_port), json.loads(payload))
            except Exception as exc:
                query("UPDATE releases SET armed=0 WHERE id=?", (token,), write=True)
                if slot not in optical.drive_active_job:
                    seen.discard(slot)
                raise HTTPException(409, getattr(exc, "detail", str(exc))) from exc
    result = {"armed": armed}
    if release.drive_action == "start":
        result["started"] = True
    return result


@app.post("/api/disarm")
def disarm():
    with control_lock:
        query("UPDATE releases SET armed=0 WHERE drive_port IS NULL", write=True)
    return {"ok": True}


class DriveControl(BaseModel):
    port: str = Field(max_length=256)
    action: str = Field(pattern="^(open|close|stop-waiting|cancel)$")
    pending_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    job_id: str | None = Field(default=None, max_length=64)


@app.post("/api/drives/{slot}/control")
def drive_command(slot: str, command: DriveControl):
    with control_lock:
        if configured_control_ports().get(slot) != command.port:
            raise HTTPException(409, "Drive mapping changed. Refresh before retrying.")
        row = selected_release(command.port)
        if command.action == "stop-waiting":
            if not row or row["id"] != command.pending_id:
                raise HTTPException(409, "The waiting request changed. Refresh before retrying.")
            query("UPDATE releases SET armed=0 WHERE id=?", (row["id"],), write=True)
            return {"ok": True}
        drive = verified_drive(slot, command.port)
        state = media_state(drive)
        if command.action == "cancel":
            active_job = drive.get("active_job") or {}
            if not command.job_id or active_job.get("id") != command.job_id:
                raise HTTPException(409, "The rip changed. Refresh before retrying.")
            result = optical.cancel_rip(slot, authorization=None, expected_job_id=command.job_id)
            if row:
                query("UPDATE releases SET armed=0 WHERE id=?", (row["id"],), write=True)
            return result
        if drive.get("active_job") or state == "unknown":
            raise HTTPException(409, "Drive is busy or its tray state is not verified.")
        if command.action == "open":
            if state not in {"disc", "empty"} or (state == "disc" and (row or selected_release())):
                raise HTTPException(409, "Stop waiting before opening a loaded drive.")
            return optical.eject(slot, authorization=None)
        if state != "open":
            raise HTTPException(409, "Only a verified open tray can be closed.")
        return optical.close(slot, authorization=None)


class Assignment(BaseModel):
    track: str
    name: str = Field(min_length=1, max_length=160)
    category: str = Field(pattern="^(episode|feature|extras|behind the scenes|deleted scenes|interviews|featurettes|trailers)$")
    episode: int | None = Field(default=None, ge=1, le=999)


@app.get("/api/review/{job_id}")
def review(job_id: str):
    rows = query("SELECT j.*, r.body FROM jobs j JOIN releases r ON j.release=r.id "
                 "WHERE j.id=? AND j.state='review'", (job_id,))
    if not rows:
        raise HTTPException(404, "Review item unavailable")
    item = rows[0]
    return {"title": json.loads(item["body"])["title"], "detail": item["detail"],
            "tracks": list(pending_tracks(item))}


def pending_tracks(item):
    folder = Path(item["folder"])
    files = tracks(folder, {".mkv"})
    assigned = {row["track"] for row in query("SELECT track FROM assignments WHERE job=?", (item["id"],))}
    release = json.loads(item["body"])
    if item["detail"].startswith("Main feature added"):
        title = safe_name(release["title"])
        display = f'{title} ({release["year"]})' if release.get("year") else title
        feature = MEDIA / "1 ~ Movies" / display / f"{display}.mkv"
        if feature.is_file():
            same_size = [file for file in files if file.stat().st_size == feature.stat().st_size]
            if same_size:
                feature_hash = digest(feature)
                assigned.update(str(file.relative_to(folder)) for file in same_size if digest(file) == feature_hash)
    return {str(path.relative_to(folder)): path for path in files
            if str(path.relative_to(folder)) not in assigned}


@app.post("/api/review/{job_id}")
def resolve_review(job_id: str, assignments: list[Assignment]):
    if not assignments:
        raise HTTPException(422, "Assign at least one track.")
    rows = query("SELECT j.*, r.body FROM jobs j JOIN releases r ON j.release=r.id "
                 "WHERE j.id=? AND j.state='review'", (job_id,))
    if not rows:
        raise HTTPException(404, "Review item unavailable")
    item = rows[0]
    if item["detail"].startswith(("Interrupted", "Ripping ended")):
        raise HTTPException(409, "This rip did not finish verification. Re-rip the disc.")
    release = json.loads(item["body"])
    folder = Path(item["folder"])
    allowed = pending_tracks(item)
    done = set()
    title = safe_name(release["title"])
    display = f'{title} ({release["year"]})' if release.get("year") else title
    library_root(MEDIA, release["media_type"])  # Check that the configured library is mounted.
    base = release_destination(MEDIA, release, item["disc"])
    try:
        for assignment in assignments:
            source = allowed.get(assignment.track)
            if source is None:
                raise ValueError("Unknown staged track")
            if assignment.category == "episode":
                if release["media_type"] != "tv" or not assignment.episode:
                    raise ValueError("Episode number is required for a TV track")
                target = base / f'{display} S{release["season"]:02}E{assignment.episode:02} - {safe_name(assignment.name)}.mkv'
            elif assignment.category == "feature":
                if release["media_type"] != "movie":
                    raise ValueError("Feature is only available for movies")
                name = display if assignment.name == "Main" else f"{display} - {safe_name(assignment.name)}"
                target = base / (name + ".mkv")
            else:
                target = base / assignment.category / (safe_name(assignment.name) + ".mkv")
            verified_copy(source, target)
            done.add(assignment.track)
            query("INSERT OR IGNORE INTO assignments VALUES (?, ?)", (job_id, assignment.track), write=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    if done == allowed.keys():
        query("UPDATE jobs SET state='added', detail='Verified review import' WHERE id=?", (job_id,), write=True)
        clear_stage(folder)
    return {"imported": len(done), "remaining": len(allowed.keys() - done)}
