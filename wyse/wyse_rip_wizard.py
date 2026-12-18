"""Explicit one-drive rip wizard for the opt-in Wyse MIS overlay."""
import json
import os
import re
import shutil
import stat
import threading
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

LETTERS = ("A", "B", "C", "D")
WIZARD_ID_PREFIX = "wizard-"

class WizardStart(BaseModel):
    request_id: UUID
    drive: str
    release: dict

def _same_origin(request):
    origin = request.headers.get("origin", "")
    try:
        supplied = urlsplit(origin)
        current = urlsplit(str(request.base_url))
    except ValueError:
        raise HTTPException(403, "A same-origin browser request is required.")
    if (not origin or supplied.netloc != current.netloc or supplied.scheme != current.scheme
            or supplied.path or supplied.query or supplied.fragment):
        raise HTTPException(403, "A same-origin browser request is required.")

class ExplicitRip:
    def __init__(self, mis, validate_hardware=True):
        self.mis = mis

        class WizardRelease(mis.Release):
            # The old native route still requires its photos; only Add Disc omits them.
            photos: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
            barcode: str | None = Field(default=None, pattern=r"^[0-9]{6,14}$")

        self.release_model = WizardRelease
        self.start_lock = threading.Lock()
        self.validate_hardware = validate_hardware

    def _validation(self, drive, raw):
        if drive not in LETTERS:
            raise HTTPException(422, "Select drive A, B, C or D.")
        try:
            release = self.release_model.model_validate(raw)
        except ValidationError as exc:
            errors = [{k: v for k, v in e.items() if k in ("loc", "msg", "type")}
                      for e in exc.errors()]
            raise HTTPException(422, errors) from None
        if not release.title.strip():
            raise HTTPException(422, "Enter a title.")
        if release.photos is not None:
            box = self.mis.STATE / "boxes" / release.photos
            photos = [any((box / (side + suffix)).is_file()
                          for suffix in (".jpg", ".png", ".webp")) for side in ("front", "back")]
            if not (box / "ocr.json").is_file() or not all(photos):
                raise HTTPException(422, "The supplied cover photos could not be found.")
        if release.first_disc + release.disc_count - 1 > 999:
            raise HTTPException(422, "Disc numbering exceeds the supported range.")
        if release.media_type == "other":
            raise HTTPException(422, "The selected media type is catalogue-only, not a physical rip.")
        if release.media_type in ("music", "audiobook") and not release.creator.strip():
            raise HTTPException(422, "Enter the artist or author.")
        if release.media_type == "tv" and release.season is None:
            raise HTTPException(422, "Enter the season number.")
        body = release.model_dump()
        body["title"] = release.title.strip()
        body["_wizard_drive"] = drive
        return body

    def _preflight(self, drive):
        o = self.mis.optical
        if drive in o.drive_active_job:
            raise HTTPException(409, "This drive is already ripping.")
        if self.validate_hardware:
            # A label must be backed by a stable administrator-assigned optical device.
            try:
                link = Path(o.get_device(drive))
                actual = link.resolve(strict=True)
                if (link.parent not in (Path("/dev/disk/by-path"), Path("/dev/disk/by-id")) or
                        actual.parent != Path("/dev") or not re.fullmatch(r"sr[0-9]+", actual.name)
                        or not stat.S_ISBLK(actual.stat().st_mode)):
                    raise OSError("not a persistent optical device")
                actual_devid = actual.stat().st_rdev
                for other in LETTERS:
                    if drive == other:
                        continue
                    try:
                        peer = Path(o.get_device(other)).resolve(strict=True)
                        if peer.stat().st_rdev == actual_devid:
                            raise HTTPException(409, "Two drive letters point to the same optical drive.")
                    except OSError:
                        pass
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise
            except (OSError, HTTPException) as exc:
                if isinstance(exc, HTTPException) and exc.status_code == 409:
                    raise
                raise HTTPException(409, "This drive is disconnected or has no stable mapping.") from None
        try:
            stage = self.mis.STAGING
            if not stage.is_dir() or not os.path.ismount(stage):
                raise OSError("staging missing")
            if shutil.disk_usage(stage).free < int(os.getenv("MIS_MIN_FREE_GIB", "110")) * 1024**3:
                raise OSError("low staging space")
        except (OSError, ValueError):
            raise HTTPException(503, "Verified staging storage is unavailable or low on space.") from None
        try:
            current = o.get_drive_status(drive)  # Only the selected drive; probes, never starts it.
        except (OSError, HTTPException):
            raise HTTPException(409, "The selected drive could not be read.") from None
        if not current.get("exists"):
            raise HTTPException(409, "The selected drive is disconnected.")
        if current.get("active_job") or drive in o.drive_active_job:
            raise HTTPException(409, "This drive is already ripping.")
        if not (current.get("media") or {}).get("present"):
            raise HTTPException(409, "No disc is ready in the selected drive. Insert a disc, then press RIP.")

    def _known(self, release_id, body, drive):
        hit = self.mis.query("SELECT body FROM releases WHERE id=?", (release_id,))
        if not hit:
            return None
        if json.loads(hit[0]["body"]) != body:
            raise HTTPException(409, "That request ID was already used with different rip details.")
        jobs = self.mis.query("SELECT id,disc FROM jobs WHERE release=? ORDER BY rowid DESC LIMIT 1", (release_id,))
        if not jobs:
            raise HTTPException(503, "This RIP request is reserved but has no recorded job yet. Check the selected drive before starting again.")
        row = jobs[0]
        return {"started": True, "drive": drive, "job_id": row["id"],
                "disc": row["disc"], "duplicate": True}

    def start(self, request):
        body = self._validation(request.drive, request.release)
        release_id = WIZARD_ID_PREFIX + request.request_id.hex
        with self.start_lock:
            known = self._known(release_id, body, request.drive)
            if known:
                return known
            self._preflight(request.drive)
            disc = body["first_disc"]
            # Persist the original package metadata, plus the explicitly selected physical slot.
            # The native watcher sees no armed release, even after the drive finishes.
            with self.mis.db() as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO releases (id,body,next_disc,armed) VALUES (?,?,?,0)",
                             (release_id, json.dumps(body), disc))
            # MIS native claim sets armed when it thinks a later disc should auto-start.
            # Passing a one-disc request to the native claim guarantees it writes armed=0;
            # the persistent release still retains the supplied package disc_count.
            effective = dict(body, first_disc=disc, disc_count=1)
            try:
                self.mis.claim_job(request.drive, {"id": release_id, "next_disc": disc}, effective)
            except Exception:
                # Native claim may have started a process before persisting the DB job.
                # Keep this request reserved forever so retries cannot start another rip.
                raise HTTPException(503, "This RIP request stopped during startup. Check the selected drive and staging before trying a new request.") from None
            result = self._known(release_id, body, request.drive)
            result["duplicate"] = False
            return result

    def job(self, job_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
            raise HTTPException(404, "Wizard job not found.")
        rows = self.mis.query("SELECT j.id,j.disc,j.state,j.detail,r.body FROM jobs j JOIN releases r "
                              "ON j.release=r.id WHERE j.id=? AND r.id LIKE 'wizard-%'", (job_id,))
        if not rows:
            raise HTTPException(404, "Wizard job not found.")
        row = rows[0]
        body = json.loads(row["body"])
        active = self.mis.active.get(job_id)
        progress = 100 if row["state"] == "added" else None
        if row["state"] == "ripping" and active is not None:
            current = getattr(active, "progress", None)
            if isinstance(current, (int, float)) and not isinstance(current, bool) and 0 <= current <= 100:
                progress = current
        return {"job_id": row["id"], "drive": body["_wizard_drive"], "disc": row["disc"],
                "title": body["title"], "state": row["state"], "progress": progress,
                "detail": row["detail"]}

def install_wizard(app, mis):
    """Call only from the opt-in ASGI overlay; core MIS module on disk stays untouched."""
    barcode_paths = [r for r in app.router.routes if getattr(r, "path", None) == "/api/barcode/{code}"
                     and "GET" in (getattr(r, "methods", None) or set())]
    if len(barcode_paths) != 1:
        raise RuntimeError("Cannot verify legacy MIS barcode route; wizard not enabled.")
    legacy = [r for r in app.router.routes if getattr(r, "path", None) == "/api/release"
              and "POST" in (getattr(r, "methods", None) or set())]
    if len(legacy) != 1:
        raise RuntimeError("Cannot verify legacy MIS start route; wizard not enabled.")
    app.router.routes.remove(legacy[0])
    # Preserve the native watcher for finish/review, but suppress its automatic arm-selection
    # in this process even if a stale DB, an old browser tab, or external code sets armed=1.
    mis.selected_release = lambda: None
    wiz = ExplicitRip(mis)
    app.router.routes.remove(barcode_paths[0])

    async def barcode_with_local_history(code: str):
        if not re.fullmatch(r"[0-9]{6,14}", code):
            raise HTTPException(422, "Enter a 6–14 digit barcode.")
        import asyncio
        local = await asyncio.to_thread(mis.query,
            "SELECT body FROM releases WHERE json_valid(body) AND json_extract(body, '$.barcode')=? "
            "ORDER BY rowid DESC LIMIT 12", (code,))
        out, seen = [], set()
        for row in local:
            body = json.loads(row["body"])
            title = body.get("title")
            ident = (title, body.get("year"), body.get("media_type"), body.get("season"))
            if isinstance(title, str) and title.strip() and ident not in seen:
                seen.add(ident)
                out.append({k:body[k] for k in ("title", "year", "media_type", "creator", "season", "runtime") if k in body})
                out[-1]["source"] = "MIS history"
        return out if out else await mis.barcode(code)

    def explicit_start(body: WizardStart, request: Request):
        _same_origin(request)
        return wiz.start(body)

    def legacy_disabled():
        raise HTTPException(409, "Automatic ripping is disabled. Use the Scan wizard's explicit RIP button.")

    app.add_api_route("/api/barcode/{code}", barcode_with_local_history, methods=["GET"])
    app.add_api_route("/api/release", legacy_disabled, methods=["POST"], include_in_schema=False)
    app.add_api_route("/api/wizard/rip", explicit_start, methods=["POST"])
    app.add_api_route("/api/wizard/jobs/{job_id}", wiz.job, methods=["GET"])
    return wiz

