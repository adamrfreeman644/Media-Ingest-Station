"""Explicit operator-initiated barcode metadata providers. No rip or state writes."""

import asyncio
import os
import re
import unicodedata

import httpx


CODE = re.compile(r"^(?:[0-9]{6,14}|[0-9]{9}X)$")
DATE = re.compile(r"^[0-9]{4}(?:-[0-9]{2}(?:-[0-9]{2})?)?$")
ISBN_PREFIX = ("978", "979")
SEASON = re.compile(r"\bseason\s+([0-9]{1,2})\b", re.I)
TV = re.compile(r"\b(?:tv series|television series|complete series|season [0-9]+)\b", re.I)
AUDIO = re.compile(r"\b(?:audio ?book|unabridged|abridged|audio book)\b", re.I)
MUSIC = re.compile(r"\b(?:audio cd|music cd|soundtrack|album)\b", re.I)
VIDEO = re.compile(r"\b(?:dvd|blu[- ]?ray|4k uhd|motion picture|film)\b", re.I)
UPC_URL = "https://api.upcitemdb.com/prod"
BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"
MUSIC_URL = "https://musicbrainz.org/ws/2/release/"
OMDB_URL = "https://www.omdbapi.com/"


def isbn_code(code):
    if re.fullmatch(r"[0-9]{9}[0-9X]", code):
        values = [10 if x == "X" else int(x) for x in code]
        return sum(x * (10 - i) for i, x in enumerate(values)) % 11 == 0
    if len(code) == 13 and code.isascii() and code.isdigit() and code.startswith(ISBN_PREFIX):
        return sum(int(x) * (1 if i % 2 == 0 else 3) for i, x in enumerate(code)) % 10 == 0
    return False


def normalize_code(value):
    result = re.sub(r"[\s-]+", "", value).upper()
    if not CODE.fullmatch(result) or (result.endswith("X") and not isbn_code(result)):
        return None
    return result


def text(value, limit=150):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit].strip()


def year_from(value):
    year = int(value[:4]) if isinstance(value, str) and re.match(r"^[0-9]{4}", value) else 0
    return year if 1880 <= year <= 2200 else None


def date_fields(row, value):
    if isinstance(value, str) and DATE.fullmatch(value):
        year = year_from(value)
        if year:
            row["year"] = year
            row["release_date"] = value


def lookup_key(title):
    normalized = unicodedata.normalize("NFKC", title).casefold()
    normalized = re.sub(r"^the\s+", "", normalized.strip())
    return "".join(x for x in normalized if x.isalnum())


def clean_video_title(raw):
    # Keep subtitle punctuation and names. Strip only obvious catalogue/format suffixes.
    raw = re.split(r"[,;]\s*[0-9]{8,14}(?:[ ,;]|$)", raw, maxsplit=1)[0]
    raw = re.sub(r"\s*[\[(](?:dvd|blu[- ]?ray|4k(?: uhd)?|uhd)(?:[^\])]*?)[\])]\s*$", "", raw, flags=re.I)
    raw = re.sub(r"\s*[-–,:]?\s*(?:complete series|season [0-9]{1,2})(?:\s+[-–]?\s*(?:dvd|blu[- ]?ray))?\s*$", "", raw, flags=re.I)
    raw = re.sub(r"\s*[-–]?\s*(?:DVD|Blu[- ]?ray|4K UHD)\s*$", "", raw, flags=re.I)
    return text(raw.strip(" -,;–"))


async def json_get(client, url, params, headers=None):
    try:
        reply = await client.get(url, params=params, headers=headers or {})
        if reply.is_success:
            result = reply.json()
            if isinstance(result, dict):
                return result
    except (httpx.HTTPError, ValueError):
        # Do not return credentials embedded in an upstream exception URL.
        pass
    return {}


def objects(payload, key):
    value = payload.get(key)
    return [x for x in value[:8] if isinstance(x, dict)] if isinstance(value, list) else []


async def upc_items(client, code):
    if not code.isdigit() or os.getenv("MIS_UPCITEMDB", "1") == "0":
        return []
    headers = {"Accept": "application/json"}
    key = os.getenv("MIS_UPCITEMDB_KEY", "").strip()
    paid = os.getenv("MIS_UPCITEMDB_MODE", "free").lower() == "paid" and bool(key)
    if paid:
        headers.update({"user_key": key, "key_type": "3scale"})
    data = await json_get(client, UPC_URL + ("/v1/lookup" if paid else "/trial/lookup"),
                          {"upc": code}, headers)
    rows = []
    for item in objects(data, "items"):
        raw = text(item.get("title") or item.get("description"), 300)
        if not raw:
            continue
        supplied = text(item.get("media_type") or item.get("type")).casefold()
        kind = {"movie": "movie", "series": "tv", "tv": "tv", "audiobook": "audiobook", "music": "music"}.get(supplied)
        hints = " ".join(text(item.get(x), 300) for x in ("title", "category", "description"))
        if not kind:
            kind = ("tv" if TV.search(hints) else "audiobook" if AUDIO.search(hints) else
                    "music" if MUSIC.search(hints) else "movie" if VIDEO.search(hints) else None)
        row = {"title": (clean_video_title(raw) if kind in {"movie", "tv"} else text(raw)) or text(raw),
               "source": "UPCitemdb"}
        if kind:
            row["media_type"] = kind
        match = SEASON.search(raw) if kind == "tv" else None
        if match:
            row["season"] = int(match.group(1))
        # A provider date is evidence; arbitrary package/copyright text is not.
        date_fields(row, item.get("release_date"))
        if kind in {"music", "audiobook"}:
            creator = text(item.get("artist") if kind == "music" else item.get("author"))
            if creator:
                row["creator"] = creator
        rows.append(row)
    return rows


async def music_items(client, code):
    if not code.isdigit() or os.getenv("MIS_MUSICBRAINZ", "1") == "0":
        return []
    data = await json_get(client, MUSIC_URL, {"query": f'barcode:"{code}"', "fmt": "json", "limit": 5},
                          {"User-Agent": "MediaIngestStation/1.0 (private media cataloguing)"})
    rows = []
    for item in objects(data, "releases"):
        title = text(item.get("title"))
        if not title or (item.get("barcode") and item["barcode"] != code):
            continue
        names = [text(person.get("name")) for person in objects(item, "artist-credit")]
        row = {"title": title, "source": "MusicBrainz", "media_type": "music"}
        creator = text(" & ".join(x for x in names if x))
        if creator:
            row["creator"] = creator
        date_fields(row, item.get("date"))
        score = item.get("score")
        if type(score) in {float, int} and 0 <= score <= 100:
            row["confidence"] = score
        rows.append(row)
    return rows


def isbn_equivalent(code):
    if len(code) == 10 and isbn_code(code):
        body = "978" + code[:9]
        return body + str((-sum(int(x) * (1 if i % 2 == 0 else 3) for i, x in enumerate(body))) % 10)
    return code


async def books_items(client, code):
    if not isbn_code(code) or os.getenv("MIS_GOOGLE_BOOKS", "1") == "0":
        return []
    params = {"q": "isbn:" + code, "maxResults": 5}
    key = os.getenv("MIS_GOOGLE_BOOKS_KEY", "").strip()
    if key:
        params["key"] = key
    data = await json_get(client, BOOKS_URL, params)
    rows = []
    for item in objects(data, "items"):
        info = item.get("volumeInfo")
        if not isinstance(info, dict):
            continue
        matches = [normalize_code(x["identifier"]) for x in objects(info, "industryIdentifiers")
                   if x.get("type") in {"ISBN_10", "ISBN_13"} and isinstance(x.get("identifier"), str)]
        if not any(x and isbn_code(x) and isbn_equivalent(x) == isbn_equivalent(code) for x in matches):
            continue
        title = text(info.get("title"))
        if not title:
            continue
        subtitle = text(info.get("subtitle"))
        row = {"title": text(f"{title}: {subtitle}") if subtitle else title,
               "source": "Google Books (ISBN match)", "media_type": "audiobook"}
        authors = info.get("authors")
        if isinstance(authors, list):
            creator = text(", ".join(text(x) for x in authors[:8] if text(x)))
            if creator:
                row["creator"] = creator
        date_fields(row, info.get("publishedDate"))
        rows.append(row)
    return rows


async def enrich_omdb(client, item, key):
    if item["source"] != "UPCitemdb" or item.get("media_type") not in {"movie", "tv"}:
        return item
    kind = "series" if item["media_type"] == "tv" else "movie"
    title = item["title"]
    expected_year = item.get("year")
    args = {"apikey": key, "type": kind, "r": "json"}
    if expected_year:
        args["y"] = expected_year

    def matches(candidate):
        other = text(candidate.get("Title"))
        got_year = year_from(candidate.get("Year"))
        return (candidate.get("Type") == kind and bool(lookup_key(other))
                and lookup_key(other) == lookup_key(title)
                and (not expected_year or got_year == expected_year))

    payload = await json_get(client, OMDB_URL, {**args, "t": title})
    if payload.get("Response") == "True" and matches(payload):
        chosen = payload
    else:
        payload = await json_get(client, OMDB_URL, {**args, "s": title})
        found = [x for x in objects(payload, "Search") if matches(x)]
        if len(found) != 1:
            return item
        chosen = found[0]
    row = {**item, "title": text(chosen["Title"]), "source": "UPCitemdb + OMDb"}
    if year := year_from(chosen.get("Year")):
        row["year"] = year
    return row


async def barcode_candidates(code, client_factory=httpx.AsyncClient):
    async with client_factory(timeout=5.0, follow_redirects=False) as client:
        piles = await asyncio.gather(upc_items(client, code), music_items(client, code), books_items(client, code))
        rows = [candidate for pile in piles for candidate in pile]
        key = os.getenv("MIS_OMDB_KEY", "").strip()
        if key:
            rows = await asyncio.gather(*(enrich_omdb(client, x, key) for x in rows))
    dedup = {}
    for item in rows:
        identity = (lookup_key(item["title"]), item.get("year"), item.get("media_type"))
        dedup.setdefault(identity, item)
    return list(dedup.values())[:12]
