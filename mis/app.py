"""Media Ingest Station. The optical worker runs in this process."""

import asyncio
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import uuid
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mis.ingest import digest, import_rip, library_root, safe_name, tracks, verified_copy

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


status = {"drives": [], "error": ""}
seen = set()
active = {}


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
        conn.execute("UPDATE releases SET armed=0")
        conn.execute("UPDATE jobs SET state='review', detail='Interrupted. Check staged files.' WHERE state='ripping'")


class Release(BaseModel):
    barcode: str = Field(pattern=r"^\d{6,14}$")
    photos: str = Field(pattern=r"^[a-f0-9]{32}$")
    title: str = Field(min_length=1, max_length=150)
    media_type: str = Field(pattern="^(movie|tv|music|audiobook|other)$")
    creator: str = Field(default="", max_length=150)
    year: int | None = Field(default=None, ge=1880, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    runtime: int | None = Field(default=None, ge=1, le=900)
    first_disc: int = Field(default=1, ge=1, le=999)
    disc_count: int = Field(default=1, ge=1, le=999)


def selected_release():
    rows = query("SELECT * FROM releases WHERE armed=1 LIMIT 1")
    return rows[0] if rows else None


def scan_drives():
    devices = optical.scan_optical_devices()
    detected = {item["device"] for item in devices}
    configured = os.environ.get("MIS_DRIVES", "").split()
    paths = configured or sorted(detected)
    with optical.drive_map_lock:
        optical.DRIVE_MAP.clear()
        optical.DRIVE_MAP.update({f"BAY{i}": {"device": p, "id_path": None}
                                  for i, p in enumerate(paths, 1)})
    return optical.drives(authorization=None)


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
    request = optical.RipRequest(
        title=release["title"], year=release.get("year"), season=release.get("season"),
        disc=row["next_disc"], barcode=release["barcode"], media_type=kind,
        creator=release.get("creator") or None, auto_eject=True,
    )
    output = optical.RIP_ROOT / optical.build_output_name(request)
    if output.exists():
        raise FileExistsError(f"Staged output already exists: {output.name}")
    result = optical.start_rip(drive, request, authorization=None)["job"]
    job = optical.jobs[result["id"]]
    active[job.id] = job
    query("INSERT INTO jobs VALUES (?, ?, ?, 'ripping', '', ?)",
          (job.id, row["id"], row["next_disc"], str(job.output_dir)), write=True)
    query("UPDATE releases SET next_disc=next_disc+1, armed=? WHERE id=?",
          (int(row["next_disc"] < release["first_disc"] + release["disc_count"] - 1), row["id"]),
          write=True)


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


async def watch_drives():
    while True:
        try:
            for key, job in list(active.items()):
                if job.state not in optical.ACTIVE_STATES and job.drive not in optical.drive_active_job:
                    await asyncio.to_thread(finish_job, job)
                    active.pop(key, None)
            drives = await asyncio.to_thread(scan_drives)
            status["drives"] = drives
            for drive in drives:
                name = drive["name"]
                if not drive["media"].get("present"):
                    seen.discard(name)
                    continue
                if name in seen or drive["active_job"]:
                    continue
                row = selected_release()
                if not row:
                    continue
                seen.add(name)
                release = json.loads(row["body"])
                try:
                    await asyncio.to_thread(claim_job, name, row, release)
                    status["error"] = ""
                except Exception as exc:
                    status["error"] = f"{name}: {getattr(exc, 'detail', str(exc))}. Reinsert to retry."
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
    reviews = query("SELECT j.id,j.disc,j.detail,r.body FROM jobs j JOIN releases r ON j.release=r.id "
                    "WHERE j.state='review' ORDER BY j.rowid DESC LIMIT 20")
    for item in reviews:
        item["title"] = json.loads(item.pop("body"))["title"]
    recent = query("SELECT j.disc,j.detail,r.body FROM jobs j JOIN releases r ON j.release=r.id "
                   "WHERE j.state='added' ORDER BY j.rowid DESC LIMIT 3")
    return {**status, **settings, "armed": json.loads(row["body"])["title"] if row else None,
            "reviews": reviews, "recent": [{"title": json.loads(item["body"])["title"],
                                            "disc": item["disc"]} for item in recent]}


@app.get("/api/barcode/{code}")
async def barcode(code: str):
    if not re.fullmatch(r"\d{6,14}", code):
        raise HTTPException(422, "Enter a 6–14 digit barcode.")
    async with httpx.AsyncClient(timeout=7) as client:
        results = await asyncio.gather(
            client.get("https://api.upcitemdb.com/prod/trial/lookup", params={"upc": code}),
            client.get("https://musicbrainz.org/ws/2/release/",
                       params={"query": f"barcode:{code}", "fmt": "json", "limit": 5},
                       headers={"User-Agent": "MediaIngestStation/0.1 (private media cataloguing)"}),
            return_exceptions=True,
        )
    candidates = []
    for index, result in enumerate(results):
        if not isinstance(result, httpx.Response) or not result.is_success:
            continue
        try:
            data = result.json()
        except ValueError:
            continue
        if index == 0:
            candidates.extend({"title": x["title"], "source": "UPCitemdb"}
                              for x in data.get("items", [])[:5] if x.get("title"))
        else:
            candidates.extend({"title": x["title"], "source": "MusicBrainz", "media_type": "music",
                               "creator": " & ".join(y["name"] for y in x.get("artist-credit", [])
                                                    if y.get("name"))}
                              for x in data.get("releases", [])[:5] if x.get("title"))
    return candidates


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


@app.post("/api/release")
def arm(release: Release):
    if not (STATE / "boxes" / release.photos / "ocr.json").is_file():
        raise HTTPException(422, "Upload both box photos first.")
    if release.first_disc + release.disc_count - 1 > 999:
        raise HTTPException(422, "Disc numbering exceeds the supported range.")
    if release.media_type in {"music", "audiobook"} and not release.creator.strip():
        raise HTTPException(422, "Enter the artist or author.")
    if release.media_type == "tv" and release.season is None:
        raise HTTPException(422, "Enter the season number.")
    token = uuid.uuid4().hex
    with db() as conn, conn:
        conn.execute("UPDATE releases SET armed=0")
        conn.execute("INSERT INTO releases VALUES (?, ?, ?, ?)",
                     (token, release.model_dump_json(), release.first_disc, int(release.media_type != "other")))
    return {"armed": release.media_type != "other"}


@app.post("/api/disarm")
def disarm():
    query("UPDATE releases SET armed=0", write=True)
    return {"ok": True}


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
    base = library_root(MEDIA, release["media_type"]) / display
    if release["media_type"] == "tv":
        base /= f'Season {release["season"]:02}'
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
