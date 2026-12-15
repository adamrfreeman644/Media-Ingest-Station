"""Optional private Discord inbox for explicit YouTube video or playlist URLs."""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import discord

from mis.ingest import library_root, safe_name, verified_copy


def youtube_request(text):
    try:
        parsed = urlsplit(text.strip().strip("<>"))
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    values = parse_qs(parsed.query)
    host = parsed.netloc.lower()
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if parsed.path == "/playlist":
            value = values.get("list", [""])[0]
            if re.fullmatch(r"[A-Za-z0-9_-]{10,80}", value):
                return value, f"https://www.youtube.com/playlist?list={value}", True
            return None
        video = values.get("v", [""])[0] if parsed.path == "/watch" else ""
        if parsed.path.startswith(("/shorts/", "/live/")):
            video = parsed.path.split("/")[2]
    elif host == "youtu.be":
        video = parsed.path.strip("/")
    else:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        return video, f"https://www.youtube.com/watch?v={video}", False
    return None


async def ingest(state, staging, media, requested):
    key, url, playlist = requested
    destination = library_root(media, "youtube")
    if not staging.is_mount():
        raise OSError("Staging disk is not mounted")
    if shutil.disk_usage(staging).free < 10 * 1024**3:
        raise OSError("Staging disk is low on space")
    folder = staging / "youtube" / key
    folder.mkdir(parents=True, exist_ok=True)
    command = [
        "yt-dlp", "--ignore-config", "--no-progress",
        "--no-playlist" if not playlist else "--yes-playlist",
        "--write-info-json", "--no-write-comments", "--restrict-filenames",
        "--merge-output-format", "mkv", "-P", str(folder), "-o", "%(id)s.%(ext)s", "--", url,
    ]
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, error = await asyncio.wait_for(process.communicate(), timeout=7200)
    except (TimeoutError, asyncio.CancelledError):
        process.kill()
        await process.wait()
        raise
    if process.returncode:
        raise OSError(error.decode(errors="replace").strip().splitlines()[-1][:220]
                      if error else "Download failed")
    count = 0
    for video in sorted(folder.iterdir()):
        if video.suffix.lower() not in {".mp4", ".mkv", ".webm"} or not re.fullmatch(r"[\w-]{11}", video.stem):
            continue
        meta = json.loads(video.with_suffix(".info.json").read_text())
        record = state / "youtube" / f"{video.stem}.done"
        if record.is_file():
            continue
        channel = safe_name(meta.get("channel") or meta.get("uploader") or "Unknown channel")
        target_folder = destination / channel
        if playlist:
            target_folder /= safe_name(meta.get("playlist_title") or key)
        date = meta.get("upload_date") or ""
        prefix = f"{date} - " if re.fullmatch(r"\d{8}", date) else ""
        name = safe_name(prefix + str(meta.get("title") or video.stem))
        target = target_folder / f"{name} [{video.stem}]{video.suffix}"
        verified_copy(video, target)
        record.parent.mkdir(exist_ok=True)
        record.write_text(str(target))
        video.unlink()
        count += 1
    return count


async def run(state: Path, staging: Path, media: Path):
    channel_id = int(os.environ["MIS_DISCORD_CHANNEL"])
    users = {int(value) for value in os.environ["MIS_DISCORD_USERS"].split()}
    if not users:
        raise RuntimeError("MIS_DISCORD_USERS is required")
    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    serial = asyncio.Lock()

    @client.event
    async def on_message(message):
        if message.channel.id != channel_id or message.author.bot or message.author.id not in users:
            return
        requested = youtube_request(message.content)
        if not requested:
            return
        await message.add_reaction("📥")
        try:
            async with serial:
                if not requested[2] and (state / "youtube" / f"{requested[0]}.done").is_file():
                    await message.reply("Already filed in the YouTube library.", mention_author=False)
                    return
                count = await ingest(state, staging, media, requested)
            await message.reply(f"Filed {count} new video(s) for Jellyfin to scan.", mention_author=False)
        except Exception as exc:
            await message.reply(f"Import paused: {str(exc)[:250]}", mention_author=False)

    async with client:
        await client.start(os.environ["MIS_DISCORD_TOKEN"])
