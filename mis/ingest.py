"""Verified, collision-safe imports into pre-existing library roots."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOTS = {
    "movie": "1 ~ Movies",
    "tv": "2 ~ TV",
    "music": "3 ~ Music",
    "audiobook": "4 ~ Audiobooks",
    "youtube": "YouTube",
}


def safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", str(value)).strip(" .")
    if not value or value in {".", ".."}:
        raise ValueError("Missing a usable title or filename")
    return value[:160].rstrip(" .")


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def verified_copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.is_file() and not target.is_symlink() and digest(source) == digest(target):
            return
        raise FileExistsError(f"Destination already exists: {target.name}")
    descriptor, name = tempfile.mkstemp(prefix=".mis-", dir=target.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        shutil.copyfile(source, temporary)
        if digest(source) != digest(temporary):
            raise OSError(f"Copy verification failed: {source.name}")
        # Publish a complete file atomically without replacing an existing destination.
        os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def library_root(media, kind):
    root = media / ROOTS[kind]
    if not root.is_dir():
        raise OSError(f"Library folder unavailable: {root}")
    return root


def tracks(folder, extensions):
    return sorted(path for path in folder.rglob("*")
                  if path.is_file() and not path.is_symlink() and path.suffix.lower() in extensions)


def duration(path):
    reply = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, timeout=25, check=True,
    )
    return float(reply.stdout)


def release_destination(media, release, disc):
    kind = release["media_type"]
    title = safe_name(release["title"])
    display = f'{title} ({release["year"]})' if release.get("year") else title
    root = media / ROOTS[kind]
    if kind in {"music", "audiobook"}:
        if kind == "audiobook" and release.get("narrator"):
            title = f'{title} {{{safe_name(release["narrator"])}}}'
        return root / safe_name(release["creator"]) / title / f"Disc {disc:02}"
    if kind == "tv":
        return root / display / f'Season {release["season"]:02}'
    return root / display


def import_rip(media, folder, release, disc):
    kind = release["media_type"]
    title = safe_name(release["title"])
    display = f'{title} ({release["year"]})' if release.get("year") else title
    library_root(media, kind)
    destination = release_destination(media, release, disc)
    if kind in {"music", "audiobook"}:
        audio = tracks(folder, {".flac"} if kind == "music" else {".mp3"})
        if not audio:
            raise ValueError("No verified audio tracks")
        for path in audio:
            verified_copy(path, destination / safe_name(path.name))
        return None

    video = tracks(folder, {".mkv"})
    if not video:
        raise ValueError("No verified video tracks")
    if kind == "tv":
        return "Match the ripped tracks to episode numbers or bonus features before importing."
    if disc > 1:
        return "Review this additional movie disc before assigning its tracks."
    main = video[0]
    if len(video) > 1:
        ranked = sorted(((duration(path), path) for path in video), reverse=True)
        expected = release.get("runtime")
        if not expected or abs(ranked[0][0] / 60 - expected) > max(5, expected * .08):
            return "Check which track is the main feature against the box runtime."
        if ranked[1][0] >= ranked[0][0] * .75:
            return "Multiple feature-length tracks need review."
        main = ranked[0][1]
    verified_copy(main, destination / f"{display}.mkv")
    if len(video) > 1:
        return "Main feature added. Unidentified bonus tracks are still in staging."
    return None
