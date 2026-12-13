"""Watch · Library: find a movie, add it through Real-Debrid, keep it on the server, watch it in a party.

    search      Cinemeta (Stremio's free catalogue, keyed by IMDb id) for titles,
                years and posters; "Popular" is its top list
    add         Torrentio lists the copies of that IMDb id; rank() picks the best one:
                4K (HDR preferred, never a remux, a disc image or a cam), else 1080p.
                The disk guard drops any copy that would leave the server with less
                than MIN_FREE_GB free, so a big 4K gives way to 1080p; if nothing
                fits, the add fails and says so. The first copy Real-Debrid already
                has cached wins, so most adds start copying within a minute. With none
                cached, the best copy downloads on Real-Debrid and the card shows it.
                Everyone else hears "X added Y" (category "movies").
    copy        once Real-Debrid has the file, copy_worker() downloads it from a
                Real-Debrid unrestricted link onto the server's own disk, one film at a
                time: LOCAL_DIR/.incoming/<imdb>.part (Range-resumed after a restart),
                size checked, then renamed into "Title (Year) [imdbid-tt…]/file.mkv" so
                Jellyfin never sees half a file and matches the film by its id. The
                card says "Downloading to the server… 42%".
                LOCAL_DIR is the host's /home/opti3/media/movies-local, bind-mounted
                into this container at /movies-local (a Coolify storage on app 24);
                Jellyfin reads the same folder, read-only, at /media/movies-local.
                Without that mount the old flow stands: Jellyfin streams from Zurg.
    library     Jellyfin's Movies library: /media/movies-local and Real-Debrid via Zurg
                (/zurg/movies). When Jellyfin lists the local copy, the film's Real-
                Debrid torrents are deleted (never while someone is playing that copy),
                so only the local one is left, and everyone hears "Y is ready to watch".
    migrate     films that were only on Real-Debrid are copied the same way, in the
                background, one at a time and silently (migrate=1 rows: no card, no
                notification). Runs once; the flag is in meta.
    remove      the person who added a film (or an admin) can take it out: its copies on
                Real-Debrid are deleted and its local folder too. Films someone put in
                movies-local by hand (no [imdbid-…] folder) stay.
    play        a party can't play a raw 4K HDR file, so the stream is Jellyfin's 1080p
                H.264 HLS transcode, proxied here so the Jellyfin token stays on the
                server. Each viewer gets their own transcode session.

The TorBox token is Zurg's (same account, or Jellyfin never sees the file):
TORBOX_TOKEN.

DB: /data/movies.db
  adds     one row per movie someone added (or being migrated): what it is, which copy,
           its state (finding → downloading → copying → adding → ready, or failed)
           and, once it's on the server, the folder it's in
  removed  Jellyfin ids just removed, hidden until Jellyfin's rescan catches up
  meta     one-off flags (the migration ran)
"""

from __future__ import annotations

import datetime as dt
import asyncio
import hashlib
import logging
import math
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

import crcmz_identity
import slap

logger = logging.getLogger(__name__)

_DB_PATH = Path(os.environ.get("MOVIES_DB", "/data/movies.db"))
_lock = threading.Lock()
_ready = False

TORBOX_TOKEN = os.environ.get("TORBOX_TOKEN", "")
TORBOX_URL = "https://api.torbox.app/v1"
CINEMETA_URL = os.environ.get("CINEMETA_URL", "https://v3-cinemeta.strem.io").rstrip("/")
TORRENTIO_URL = os.environ.get("TORRENTIO_URL", "https://torrentio.strem.fun").rstrip("/")
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

ADDS_PER_DAY = 5        # per person; admins aren't capped
# Every try is an add (and usually a delete) on TorBox; a burst of them looks like
# abuse and can get our IP refused, so a movie gets at most MAX_ADDS.
MAX_ADDS = 3
TRY_4K = 2              # cached-copy attempts in 4K, then one in 1080p, then one to download
BLOCK_PAUSE_S = 6 * 3600
# Big Buck Bunny (public domain): if TorBox refuses even this, it's refusing us, not the film.
PROBE_HASH = "dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c"
SERVER_BLOCKED = ("TorBox is refusing new movies from our server right now (every torrent, even free "
                  "ones). It's usually temporary; try again later.")
_tb_blocked_until = 0.0
ADDING_GIVE_UP_S = 30 * 60
RESCAN_AFTER_S = 20      # Zurg notices a deleted torrent within seconds
POLL_S = 1.5            # between TorBox checks while a copy is being tried
COPY_WAIT_S = 12        # seconds to wait for a cached copy before giving up
STREAM_PREFIX = "/api/watch/movies/stream/"

# The server's own disk. Containers see it at different paths: this app writes LOCAL_DIR,
# Jellyfin reads JF_LOCAL.
LOCAL_DIR = Path(os.environ.get("MOVIES_LOCAL_DIR", "/movies-local"))
JF_LOCAL = os.environ.get("MOVIES_JELLYFIN_LOCAL", "/media/movies-local").rstrip("/")
LOCAL_UID = int(os.environ.get("MOVIES_LOCAL_UID", "1000"))
MIN_FREE_GB = float(os.environ.get("MOVIES_MIN_FREE_GB", "100"))
MIGRATE = os.environ.get("MOVIES_MIGRATE", "1") != "0"
CHUNK = 4 << 20

_IMDB = re.compile(r"^tt\d{5,10}$")
_JF_ID = re.compile(r"^[0-9a-f]{32}$")
_HASH = re.compile(r"^[0-9a-f]{40}$")
_HLS_PATH = re.compile(r"^(?:master\.m3u8|main\.m3u8|hls1/main/\d{1,6}\.ts)$")
_VIDEO_EXT = re.compile(r"\.(mkv|mp4|m4v|avi|mov|ts|webm)$", re.I)


def configured() -> bool:
    return bool(TORBOX_TOKEN) and slap.configured()


def _conn() -> sqlite3.Connection:
    global _ready
    c = sqlite3.connect(_DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    if not _ready:
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c.executescript("""
            CREATE TABLE IF NOT EXISTS adds (
                imdb      TEXT PRIMARY KEY,
                title     TEXT NOT NULL,
                year      TEXT NOT NULL DEFAULT '',
                poster    TEXT NOT NULL DEFAULT '',
                sub       TEXT NOT NULL,
                name      TEXT NOT NULL DEFAULT '',
                status    TEXT NOT NULL DEFAULT 'finding',
                progress  REAL NOT NULL DEFAULT 0,
                rd_id     TEXT NOT NULL DEFAULT '',
                release   TEXT NOT NULL DEFAULT '',
                quality   TEXT NOT NULL DEFAULT '',
                size_gb   REAL NOT NULL DEFAULT 0,
                jf_id     TEXT NOT NULL DEFAULT '',
                error     TEXT NOT NULL DEFAULT '',
                created   REAL NOT NULL,
                updated   REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS removed (
                jf_id  TEXT PRIMARY KEY,
                ts     REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (
                key    TEXT PRIMARY KEY,
                value  TEXT NOT NULL
            );
        """)
        have = {r[1] for r in c.execute("PRAGMA table_info(adds)")}
        for col, ddl in (("src_file", "TEXT NOT NULL DEFAULT ''"),     # which file of the torrent to copy
                         ("local_dir", "TEXT NOT NULL DEFAULT ''"),    # its folder under LOCAL_DIR
                         ("local_file", "TEXT NOT NULL DEFAULT ''"),
                         ("bytes_total", "INTEGER NOT NULL DEFAULT 0"),
                         ("bytes_done", "INTEGER NOT NULL DEFAULT 0"),
                         ("migrate", "INTEGER NOT NULL DEFAULT 0"),
                         ("want", "TEXT NOT NULL DEFAULT ''")):         # '' best, '4k' or '1080p': the adder's pick   # a film moved off Real-Debrid: silent
            if col not in have:
                c.execute(f"ALTER TABLE adds ADD COLUMN {col} {ddl}")
        c.commit()
        _ready = True
    return c


def _row(imdb: str) -> dict | None:
    with _conn() as db:
        r = db.execute("SELECT * FROM adds WHERE imdb = ?", (imdb,)).fetchone()
    return dict(r) if r else None


def _set(imdb: str, **cols: Any) -> None:
    cols["updated"] = time.time()
    with _lock, _conn() as db:
        db.execute(f"UPDATE adds SET {', '.join(f'{k} = ?' for k in cols)} WHERE imdb = ?", (*cols.values(), imdb))


def _public(r: dict) -> dict:
    """What the page sees about an add: no Zitadel id, no Real-Debrid id."""
    return {"imdb": r["imdb"], "title": r["title"], "year": r["year"], "poster": r["poster"],
            "status": r["status"], "progress": round(r["progress"], 1), "quality": r["quality"],
            "size_gb": r["size_gb"], "by": r["name"], "error": r["error"], "id": r["jf_id"] or None,
            "release": r.get("release") or "",
            "at": int(r["created"] * 1000)}


# ── Choosing a copy ──────────────────────────────────────────────────────────
_REJECT = re.compile(
    r"\b(cam|camrip|hdcam|ts|hdts|telesync|tc|telecine|scr|screener|dvdscr|r5|3d|hsbs|h-sbs|sbs|"
    r"remux|bdremux|iso|bdmv|complete[ .-]?(uhd[ .-]?)?blu-?ray|upscaled?|ai[ .-]?upscale|4klight|sample|trailer|featurettes?|extras|bonus|behind[ .-]the[ .-]scenes|making[ .-]of)\b",
    re.I)
_ZURG_ANIME = re.compile(r"\b[a-fA-F0-9]{8}\b")   # Zurg files these under anime, which Jellyfin doesn't read
_FLAG = re.compile(r"[\U0001F1E6-\U0001F1FF]{2}")
_SIZE = re.compile(r"💾\s*([\d.]+)\s*(GB|MB)", re.I)
_SEEDS = re.compile(r"👤\s*(\d+)")
_BOUNDS = {2160: (6.0, 45.0), 1080: (1.5, 20.0)}   # GB: not a remux, not a starved encode
_SWEET = {2160: (10.0, 35.0), 1080: (4.0, 15.0)}    # a proper encode: the quality without the remux size


def parse_stream(s: dict) -> dict | None:
    """One Torrentio stream -> {hash, release, tier, size_gb, seeders, hdr, dv}, or None."""
    h = str(s.get("infoHash") or "").lower()
    if not _HASH.match(h):
        return None
    name = str(s.get("name") or "")
    tag = name.split("\n", 1)[1] if "\n" in name else name
    tier = 2160 if re.match(r"\s*4k\b", tag, re.I) else 1080 if re.match(r"\s*1080p\b", tag, re.I) else 0
    title = str(s.get("title") or "")
    release = title.split("\n", 1)[0].strip()
    m = _SIZE.search(title)
    size = (float(m.group(1)) / (1024 if m.group(2).upper() == "MB" else 1)) if m else 0.0
    m = _SEEDS.search(title)
    seeders = int(m.group(1)) if m else 0
    hdr = bool(re.search(r"\bHDR(10\+?|10Plus)?\b", tag + " " + release, re.I))
    dv = bool(re.search(r"\b(DV|DoVi|Dolby[ .]?Vision)\b", tag + " " + release, re.I))
    return {"hash": h, "release": release, "tier": tier, "size_gb": round(size, 2), "seeders": seeders,
            "hdr": hdr, "dv": dv, "filename": str((s.get("behaviorHints") or {}).get("filename") or ""),
            "flags": _FLAG.findall(title), "multi": bool(re.search(r"\b(Multi|Dual) Audio\b", title, re.I))}


def _score(c: dict) -> float:
    rel = c["release"]
    # Seeders matter less than you'd think: a copy Real-Debrid has cached plays the same
    # whoever seeds it. They break ties and decide what downloads when nothing is cached.
    s = math.log2(c["seeders"] + 1) * 4
    if re.search(r"blu-?ray|bdrip|brrip", rel, re.I):
        s += 8
    elif re.search(r"web-?dl", rel, re.I):
        s += 6
    elif re.search(r"webrip", rel, re.I):
        s += 3
    if c["hdr"]:
        s += 5
    if c["dv"] and not c["hdr"] and not re.search(r"blu-?ray|bdrip|brrip|uhd", rel, re.I):
        # Web Dolby Vision with no HDR10 under it (profile 5) comes out green and purple when
        # transcoded. Disc DV is profile 7, always on an HDR10 base, so it's fine.
        s -= 30
    lo, hi = _SWEET[c["tier"]]
    if lo <= c["size_gb"] <= hi:
        s += 15
    elif c["size_gb"] < lo:
        s -= 10   # a "4K" this small is starved of bitrate
    return s


def rank(streams: list[dict]) -> list[dict]:
    """Every acceptable copy, best first: all the 4K ones, then the 1080p ones."""
    out = []
    for s in streams:
        c = parse_stream(s)
        if not c or not c["tier"]:
            continue
        if _REJECT.search(c["release"]) or _REJECT.search(c["filename"]):
            continue
        if _ZURG_ANIME.search(c["release"]) or _ZURG_ANIME.search(c["filename"]):
            continue
        if c["flags"] and "🇬🇧" not in c["flags"] and not c["multi"]:
            continue   # dubbed only
        lo, hi = _BOUNDS[c["tier"]]
        if not lo <= c["size_gb"] <= hi:
            continue
        c["score"] = _score(c)
        out.append(c)
    out.sort(key=lambda c: (-c["tier"], -c["score"]))
    return out


def quality_label(tier: int, hdr: bool) -> str:
    return ("4K" if tier >= 2160 else "1080p") + (" HDR" if hdr and tier >= 2160 else "")


# ── Catalogue (Cinemeta) ─────────────────────────────────────────────────────
_cache: dict[str, tuple[float, Any]] = {}


def _cached(key: str, ttl: float) -> Any:
    hit = _cache.get(key)
    return hit[1] if hit and time.time() - hit[0] < ttl else None


def _img(url: object, size: str = "medium") -> str:
    """Cinemeta images (metahub) at the size we want; anything not https is dropped."""
    u = str(url or "")
    if not u.startswith("https://"):
        return ""
    return re.sub(r"/(small|medium|large)/(tt\d+)/", f"/{size}/\\2/", u)


def _meta_row(m: dict) -> dict | None:
    imdb = str(m.get("imdb_id") or m.get("id") or "")
    if not _IMDB.match(imdb) or not m.get("name"):
        return None
    year = str(m.get("releaseInfo") or m.get("year") or "")[:4]
    genres = m.get("genres") or m.get("genre") or []
    rating = str(m.get("imdbRating") or "")
    return {"imdb": imdb, "title": str(m["name"])[:200], "year": year if year.isdigit() else "",
            "poster": _img(m.get("poster")), "background": _img(m.get("background")),
            "rating": rating if re.match(r"^\d{1,2}(\.\d)?$", rating) else "",
            "genres": [str(g)[:30] for g in genres if isinstance(g, str)][:4] if isinstance(genres, list) else [],
            "overview": str(m.get("description") or "")[:600]}


async def _cinemeta(path: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": _UA}, follow_redirects=True) as c:
            r = await c.get(f"{CINEMETA_URL}/{path}")
    except httpx.HTTPError as e:
        logger.warning("movies: cinemeta %s failed: %s", path, e)
        raise HTTPException(502, "the movie catalogue is unreachable")
    if r.status_code == 404:
        return {}
    if r.status_code >= 400:
        raise HTTPException(502, "the movie catalogue refused the request")
    try:
        return r.json()
    except ValueError:
        logger.warning("movies: cinemeta %s answered %s that isn't JSON", path, r.status_code)
        raise HTTPException(502, "the movie catalogue is unreachable")


async def search(q: str) -> list[dict]:
    q = re.sub(r"\s+", " ", q or "").strip()[:80]
    if len(q) < 2:
        return []
    key = f"search:{q.lower()}"
    if (hit := _cached(key, 3600)) is not None:
        return hit
    data = await _cinemeta(f"catalog/movie/top/search={quote(q, safe='')}.json")
    rows = [r for m in (data.get("metas") or [])[:30] if (r := _meta_row(m))]
    _cache[key] = (time.time(), rows)
    return rows


async def popular() -> list[dict]:
    if (hit := _cached("popular", 6 * 3600)) is not None:
        return hit
    data = await _cinemeta("catalog/movie/top.json")
    rows = [r for m in (data.get("metas") or [])[:40] if (r := _meta_row(m))]
    _cache["popular"] = (time.time(), rows)
    return rows


async def meta(imdb: str) -> dict | None:
    data = await _cinemeta(f"meta/movie/{imdb}.json")
    return _meta_row(data.get("meta") or {}) if data else None


# Browsing. Cinemeta's movie catalogues: "top" is what's popular now, "year" what came
# out in a year, "imdbRating" the best rated; the first and last split by genre.
GENRES = ["Action", "Adventure", "Animation", "Biography", "Comedy", "Crime", "Documentary", "Drama", "Family",
          "Fantasy", "History", "Horror", "Mystery", "Romance", "Sci-Fi", "Sport", "Thriller", "War", "Western"]
_CATALOGS = {"popular": "top", "new": "year", "top": "imdbRating"}
_YT = re.compile(r"^[A-Za-z0-9_-]{11}$")
PAGE = 50


def _this_year() -> str:
    return time.strftime("%Y")


async def catalog(kind: str, genre: str = "", skip: int = 0) -> list[dict]:
    """One page of a catalogue. `genre` is a genre (popular, top) or a year (new)."""
    if kind not in _CATALOGS:
        raise HTTPException(400, "which list?")
    if kind == "new":
        genre = genre or _this_year()
        if not re.match(r"^(19|20)\d\d$", genre):
            raise HTTPException(400, "which year?")
    elif genre and genre not in GENRES:
        raise HTTPException(400, "which genre?")
    skip = max(0, min(int(skip or 0), 1000))
    extra = "&".join(x for x in (f"genre={quote(genre, safe='')}" if genre else "", f"skip={skip}" if skip else "") if x)
    path = f"catalog/movie/{_CATALOGS[kind]}" + (f"/{extra}" if extra else "") + ".json"
    key = f"cat:{path}"
    if (hit := _cached(key, 6 * 3600)) is not None:
        return hit
    data = await _cinemeta(path)
    rows = [r for m in (data.get("metas") or []) if (r := _meta_row(m))]
    if kind == "top":
        # Cinemeta's "Featured" list isn't in rating order and has unrated new releases.
        rows = sorted((r for r in rows if r["rating"] and float(r["rating"]) >= 7.0),
                      key=lambda r: -float(r["rating"]))
    _cache[key] = (time.time(), rows)
    return rows


HOME_GENRES = ["Action", "Comedy", "Horror", "Sci-Fi", "Animation", "Thriller", "Romance", "Crime"]


async def home(genre: str = "") -> dict:
    """The Movies home: a featured film and rows of posters. With a genre, every row is that genre."""
    if genre and genre not in GENRES:
        raise HTTPException(400, "which genre?")
    if genre:
        plan = [("popular", f"Popular {genre}", "popular", genre), ("top", f"Highest rated {genre}", "top", genre)]
    else:
        y = _this_year()
        plan = [("popular", "Trending now", "popular", ""), ("new", f"New in {y}", "new", y),
                ("top", "Highest rated", "top", "")] + [(f"g-{g}", g, "popular", g) for g in HOME_GENRES]

    async def one(kind: str, g: str) -> list[dict]:
        try:
            return await catalog(kind, g)
        except HTTPException as e:
            logger.info("movies: home row %s/%s failed: %s", kind, g, e.detail)
            return []

    lists = await asyncio.gather(*(one(kind, g) for _, _, kind, g in plan))
    rows, seen = [], set()
    for (rid, title, kind, g), items in zip(plan, lists):
        # Genre rows skip films already shown higher up, so the page doesn't repeat itself.
        fresh = [m for m in items if m["imdb"] not in seen] if rid.startswith("g-") else items
        pick = (fresh if len(fresh) >= 8 else items)[:20]
        if pick:
            rows.append({"id": rid, "title": title, "kind": kind, "genre": g, "items": pick})
            seen.update(m["imdb"] for m in pick[:10])
    pool = [m for m in (lists[0] if lists else [])[:12] if m["background"]]
    # The same featured film all day, a different one tomorrow.
    featured = pool[int(time.time() // 86400) % len(pool)] if pool else None
    flat = [m for r in rows for m in r["items"]] + ([featured] if featured else [])
    states = {m["imdb"]: m for m in await annotate(flat)}
    for r in rows:
        r["items"] = [states[m["imdb"]] for m in r["items"]]
    return {"featured": states[featured["imdb"]] if featured else None, "rows": rows, "genres": GENRES}


async def details(imdb: str) -> dict:
    """Everything the movie sheet shows."""
    if not _IMDB.match(imdb or ""):
        raise HTTPException(404, "not found")
    key = f"meta:{imdb}"
    m = _cached(key, 24 * 3600)
    if m is None:
        m = (await _cinemeta(f"meta/movie/{imdb}.json")).get("meta") or {}
        _cache[key] = (time.time(), m)
    row = _meta_row(m)
    if not row:
        raise HTTPException(404, "that movie isn't in the catalogue")
    trailers = []
    for t in m.get("trailers") or []:
        yt = str((t or {}).get("source") or "")
        if _YT.match(yt) and yt not in trailers:
            trailers.append(yt)
    runtime = re.match(r"^(\d{1,3})", str(m.get("runtime") or ""))
    lst = lambda v: [str(x)[:60] for x in (v or []) if isinstance(x, str)][:8]  # noqa: E731
    return {**row, "overview": str(m.get("description") or "")[:2000], "poster": _img(m.get("poster"), "large"),
            "background": _img(m.get("background"), "large"), "logo": _img(m.get("logo")),
            "runtime": int(runtime.group(1)) if runtime else 0, "director": lst(m.get("director")),
            "cast": lst(m.get("cast")), "writer": lst(m.get("writer")), "awards": str(m.get("awards") or "")[:200],
            "country": str(m.get("country") or "").split(",")[0][:60], "trailers": trailers[:3]}


# What the party is on right now, from the Watch Party server's room list (server.py's
# chat poller hands it over every few seconds).
_rooms: dict[str, dict] = {}
_rooms_at = 0.0             # when the room list last came in at all


PARTY_QUIET_S = 10 * 60     # a room that's been off this long is "starting" when it plays again: phones ring
CHANNEL_QUIET_S = 30 * 60   # ~watchparty's @channel waits for a longer break, so it isn't spammed
PRIME_S = 120               # just after a restart, a playing room is a party already running
_last_playing: dict[str, float] = {}
_last_channel: dict[str, float] = {}
_started = time.time()


def set_rooms(rooms: list) -> None:
    global _rooms_at
    now = time.time()
    if isinstance(rooms, list):
        _rooms_at = now
    for rm in rooms if isinstance(rooms, list) else []:
        rid = str((rm or {}).get("roomId") or "").strip("/")
        if not rid:
            continue
        prev = _rooms.get(rid) or {}
        ts = rm.get("videoTS")
        r = {"video": str(rm.get("video") or ""), "paused": bool(rm.get("paused")),
             "watching": int(rm.get("participantCount") or 0), "at": now}
        # Where the film is: the room's last stamped position, run on by the clock while it
        # plays (the stamp only moves on a play, pause or seek). For the lock-screen bar.
        if isinstance(ts, (int, float)) and r["video"] == prev.get("video") and ts == prev.get("ts"):
            r["ts"], r["ts_at"] = ts, prev.get("ts_at", now)
        else:
            r["ts"], r["ts_at"] = (float(ts) if isinstance(ts, (int, float)) else 0.0), now
        _rooms[rid] = r
        if not (r["video"] and not r["paused"] and r["watching"] > 0):
            continue
        # Playing. After a quiet spell that's a party starting: tell everyone. A room already
        # playing when we come up (a restart) only primes, so a running party isn't announced twice.
        last = _last_playing.get(rid)
        _last_playing[rid] = now
        if last is None and now - _started < PRIME_S:
            _last_channel[rid] = now
            continue
        if last is None or now - last > PARTY_QUIET_S:
            ch = _last_channel.get(rid)
            to_channel = ch is None or now - ch > CHANNEL_QUIET_S
            if to_channel:
                _last_channel[rid] = now
            _in_background(announce_party, rid, r["video"], r["watching"], to_channel)


def _in_background(fn, *args) -> None:
    threading.Thread(target=fn, args=args, name="party-on", daemon=True).start()


def _video_title(url: str) -> str:
    if url.startswith(STREAM_PREFIX):
        return history_meta(url).get("title") or ""
    try:
        import watch_history
        return (watch_history.item_info(url) or {}).get("title") or ""
    except Exception:  # noqa: BLE001
        return ""


def announce_party(room: str, video: str, watching: int, to_channel: bool = True) -> None:
    """A Watch Party has something playing: a post in ~watchparty. No phone ring or push:
    calling people in is the Ring / Rally buttons."""
    if not to_channel:
        return
    title = _video_title(video)
    what = f"**{title}**" if title else "something"
    announce_channel(f"@channel 📺 The Watch Party is on: {what} is playing ({watching} watching). "
                     f"Join: {PUBLIC_URL}/app/watch/party")


def party_rooms() -> list[str]:
    """Rooms with someone in the party right now (as of the last minute's room list)."""
    now = time.time()
    return [rid for rid, r in _rooms.items() if r.get("watching") and now - r["at"] <= 60]


def now_playing(room: str, max_age: float = 60) -> dict:
    r = _rooms.get(room) or {}
    if not r or time.time() - r["at"] > max_age:
        return {"room": room, "watching": 0, "video": "", "title": "", "poster": "", "id": None, "paused": True}
    url = r["video"]
    m = re.match(re.escape(STREAM_PREFIX) + r"([0-9a-f]{32})/", url)
    info: dict = {}
    if url:
        try:
            import watch_history
            info = watch_history.item_info(url) or {}
        except Exception:  # noqa: BLE001
            info = {}
    pos = float(r.get("ts") or 0) + (0 if r["paused"] else max(0.0, time.time() - float(r.get("ts_at") or time.time())))
    return {"room": room, "watching": r["watching"], "video": url, "paused": r["paused"],
            "title": info.get("title") or "", "poster": info.get("poster") or "", "id": m.group(1) if m else None,
            "position": round(pos, 1)}


STALE_KEEP_S = 10 * 60      # the room list gone quiet: a party stays "reconnecting" this long, then ends


def live_rooms() -> list[str]:
    """Rooms for the lock screen: with a party on now, and, while the room list itself has
    stopped coming (the Watch Party server unreachable), the ones that had a party then."""
    now = time.time()
    quiet = now - _rooms_at > 60
    return [rid for rid, r in _rooms.items() if r.get("watching")
            and (now - r["at"] <= 60 or (quiet and now - r["at"] <= STALE_KEEP_S))]


def party_now(room: str) -> dict:
    """now_playing() for the lock screen, plus the position's anchor (where the film was at
    `anchor_at`; it runs on from there at normal speed while playing) and `stale` when the
    room list has gone quiet, so phones stop showing it as live but don't end it yet."""
    r = _rooms.get(room) or {}
    now = time.time()
    stale = bool(r) and now - _rooms_at > 60 and now - r["at"] > 60
    n = now_playing(room, max_age=STALE_KEEP_S if stale else 60)
    if not n.get("watching"):
        return {**n, "stale": False, "anchor_pos": 0.0, "anchor_at": now}
    return {**n, "stale": stale, "anchor_pos": float(r.get("ts") or 0), "anchor_at": float(r.get("ts_at") or now)}


async def _torrentio(imdb: str) -> list[dict]:
    try:
        async with httpx.AsyncClient(timeout=25, headers={"User-Agent": _UA}, follow_redirects=True) as c:
            r = await c.get(f"{TORRENTIO_URL}/stream/movie/{imdb}.json")
        r.raise_for_status()
        return list(r.json().get("streams") or [])
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("movies: torrentio %s failed: %s", imdb, e)
        return []


# ── Jellyfin ─────────────────────────────────────────────────────────────────
async def _movies_library_id() -> str:
    if (hit := _cached("jf:lib", 3600)) is not None:
        return hit
    folders = slap._ok(await slap._jf("GET", "/Library/VirtualFolders")) or []
    lib = next((f.get("ItemId") for f in folders if (f.get("CollectionType") or "") == "movies"), "") or ""
    _cache["jf:lib"] = (time.time(), lib)
    return lib


def _version(item: dict) -> tuple[int, bool]:
    """(height tier, HDR) of a Jellyfin movie's first video stream."""
    ms = (item.get("MediaSources") or [{}])[0]
    v = next((s for s in ms.get("MediaStreams") or [] if s.get("Type") == "Video"), {}) or {}
    w = int(v.get("Width") or 0)
    tier = 4320 if w >= 7000 else 2160 if w >= 3000 else 1080 if w >= 1700 else 720 if w else 0
    return tier, (v.get("VideoRangeType") or v.get("VideoRange") or "SDR") not in ("SDR", "Unknown", "")


def _created_ts(it: dict) -> float:
    """Jellyfin's DateCreated as a unix time (0 when missing or unreadable)."""
    raw = str(it.get("DateCreated") or "")
    try:
        return dt.datetime.fromisoformat(raw[:26].rstrip("Z").split(".")[0]).replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return 0.0


async def jellyfin_movies(refresh: bool = False) -> list[dict]:
    """The Movies library, one card per film (the best version of each), newest first.
    Each card keeps every version's id and path, which removing needs."""
    if not refresh and (hit := _cached("jf:movies", 60)) is not None:
        return hit
    lib = await _movies_library_id()
    params = {"IncludeItemTypes": "Movie", "Recursive": "true", "SortBy": "DateCreated", "SortOrder": "Descending",
              "Fields": "ProviderIds,MediaSources,Path,DateCreated,Overview", "Limit": "500"}
    if lib:
        params["ParentId"] = lib
    items = (slap._ok(await slap._jf("GET", "/Items", params=params)) or {}).get("Items") or []
    with _lock, _conn() as db:
        db.execute("DELETE FROM removed WHERE ts < ?", (time.time() - 6 * 3600,))
        gone = {r[0]: r[1] for r in db.execute("SELECT jf_id, ts FROM removed")}
    films: dict[str, list[tuple[tuple, dict]]] = {}
    for it in items:
        if not _JF_ID.match(str(it.get("Id") or "")):
            continue
        # A removed film stays hidden until Jellyfin's rescan drops it. But Jellyfin's ids
        # come from the folder: download the same film again and the new copy gets the
        # same id. Anything Jellyfin added after the removal is that new copy, not the old.
        if it["Id"] in gone and _created_ts(it) <= gone[it["Id"]]:
            continue
        tier, hdr = _version(it)
        path = str(it.get("Path") or "")
        size = int(((it.get("MediaSources") or [{}])[0] or {}).get("Size") or 0)
        # An upscale is never the version to play; 8K can't be transcoded in time. The copy
        # on the server's disk beats the same film on Real-Debrid; then the bigger encode.
        rank_ = (0 if re.search(r"upscale", path, re.I) or tier > 2160 else 1, tier, hdr,
                 path.startswith(JF_LOCAL + "/"), size)
        imdb = (it.get("ProviderIds") or {}).get("Imdb") or ""
        key = imdb or f"jf:{(it.get('Name') or '').lower()}:{it.get('ProductionYear')}"
        films.setdefault(key, []).append((rank_, {
            "id": it["Id"], "imdb": imdb, "title": it.get("Name") or "", "year": str(it.get("ProductionYear") or ""),
            "quality": quality_label(tier, hdr) if tier >= 1080 else "", "overview": (it.get("Overview") or "")[:600],
            "poster": f"/api/watch/movies/poster/{it['Id']}", "added": it.get("DateCreated") or "", "path": path}))
    out = []
    for versions in films.values():
        card = dict(max(versions, key=lambda v: v[0])[1])
        card["versions"] = [{"id": v["id"], "path": v["path"]} for _, v in versions]
        card["added"] = max(v["added"] for _, v in versions)
        out.append(card)
    out.sort(key=lambda c: c["added"], reverse=True)
    _cache["jf:movies"] = (time.time(), out)
    return out


async def library_index() -> dict[str, dict]:
    return {m["imdb"]: m for m in await jellyfin_movies() if m["imdb"]}


_STREAM_ID = re.compile(r"^/api/watch/movies/stream/([0-9a-f]{32})/")


async def stream_posters(urls: list[str]) -> dict[str, str]:
    """Library stream URL -> the film's poster, for watch history (which only keeps the
    URL, so Continue watching had no artwork)."""
    ids = {u: m.group(1) for u in urls if (m := _STREAM_ID.match(u or ""))}
    if not ids:
        return {}
    by_id = {v["id"]: c.get("poster") or "" for c in await jellyfin_movies() for v in c.get("versions") or []}
    return {u: by_id[i] for u, i in ids.items() if by_id.get(i)}


async def _rescan() -> None:
    lib = await _movies_library_id()
    path = f"/Items/{lib}/Refresh" if lib else "/Library/Refresh"
    await slap._jf("POST", path, params={"Recursive": "true", "MetadataRefreshMode": "Default",
                                           "ImageRefreshMode": "Default"})


# ── TorBox ───────────────────────────────────────────────────────────────────
async def _tb(method: str, path: str, **kw) -> Any:
    if not TORBOX_TOKEN:
        raise HTTPException(503, "adding movies isn't set up yet")
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.request(method, f"{TORBOX_URL}{path}",
                                headers={"Authorization": f"Bearer {TORBOX_TOKEN}"}, **kw)
    except httpx.HTTPError as e:
        logger.warning("movies: torbox %s %s failed: %s", method, path.split("/")[1:3], e)
        raise HTTPException(502, "TorBox is unreachable")
    if r.status_code == 429:
        raise HTTPException(429, "TorBox says we're asking too often. Try again in a few minutes.")
    if r.status_code >= 400:
        logger.warning("movies: torbox %s answered %s: %s", path.split("/")[1:3], r.status_code, r.text[:200])
        raise HTTPException(502, "TorBox refused the request")
    body = r.json() if r.content else {}
    if not body.get("success"):
        detail = body.get("detail") or body.get("error") or "TorBox error"
        # "hash_exists_already" means TorBox already has it — treat as success and re-fetch list
        if body.get("error") == "TORRENT_EXISTS":
            return body.get("data")
        logger.warning("movies: torbox %s %s: %s", method, path, detail)
        return None
    return body.get("data")


async def _tb_delete(tid: int | str) -> None:
    try:
        await _tb("POST", "/api/torrents/controltorrent",
                  json={"torrent_id": int(tid), "operation": "delete"})
    except HTTPException:
        logger.info("movies: couldn't remove a TorBox torrent")


async def _try_copy(c: dict, *, keep: bool, wait_s: float | None = None) -> tuple[str, str] | None:
    """Add one copy to TorBox. Returns (torrent_id:file_id, status) when complete (or
    `keep` is set); otherwise deletes it again and returns None."""
    if wait_s is None:
        wait_s = COPY_WAIT_S
    try:
        added = await _tb("POST", "/api/torrents/createtorrent",
                          data={"magnet": f"magnet:?xt=urn:btih:{c['hash']}"})
    except HTTPException as e:
        if e.status_code not in (451, 502):
            raise
        c["blocked"] = True
        logger.info("movies: TorBox couldn't add %s; trying the next copy", c["release"][:60])
        return None
    tid = str((added or {}).get("torrent_id") or "")
    if not tid:
        return None
    try:
        deadline = time.time() + wait_s
        info: dict = {}
        while time.time() < deadline:
            info = await _tb("GET", "/api/torrents/mylist", params={"id": tid}) or {}
            st = info.get("status")
            cached = info.get("cached", False)
            if st == "completed" or cached:
                # Pick the largest video file
                files = info.get("files") or []
                vids = [f for f in files if _VIDEO_EXT.search(f.get("name") or "")
                        and not re.search(r"sample|trailer|extras?/", f.get("name") or "", re.I)]
                pick = max(vids, key=lambda f: f.get("size") or 0) if vids else (files[0] if files else None)
                file_id = str(pick["id"]) if pick else "0"
                return f"{tid}:{file_id}", "downloaded"
            elif st in ("error", "stalled", "paused") and not keep:
                break
            elif st == "downloading" and not keep and not cached:
                # Give it a few polls before giving up on a cache hit
                if time.time() > deadline - wait_s / 2:
                    break
            await asyncio.sleep(POLL_S)
        if keep and info.get("status") not in ("error",):
            files = info.get("files") or []
            vids = [f for f in files if _VIDEO_EXT.search(f.get("name") or "")]
            pick = max(vids, key=lambda f: f.get("size") or 0) if vids else (files[0] if files else None)
            file_id = str(pick["id"]) if pick else "0"
            return f"{tid}:{file_id}", str(info.get("status") or "queued")
    except HTTPException:
        pass
    await _tb_delete(tid)
    return None


# ── The server's own disk ────────────────────────────────────────────────────
class _Refused(Exception):
    """A copy that can't happen: the add fails with this message."""


def local_on() -> bool:
    """Is the server's movie folder mounted here? Without it Jellyfin streams from Zurg."""
    return LOCAL_DIR.is_dir()


def _gb(n: float) -> str:
    return f"{n / 2**30:.0f} GB"


def _reserved(skip: str = "") -> int:
    """Bytes still to land for copies already promised, so two adds can't both take the last 100 GB."""
    with _conn() as db:
        rows = db.execute("SELECT imdb, size_gb, bytes_total, bytes_done FROM adds "
                          "WHERE status IN ('downloading', 'copying')").fetchall()
    return sum(max(0, (r["bytes_total"] or int(r["size_gb"] * 2**30)) - r["bytes_done"]) for r in rows if r["imdb"] != skip)


def _room(skip: str = "") -> int:
    """Bytes a new copy may use without the disk dropping under MIN_FREE_GB free."""
    return shutil.disk_usage(LOCAL_DIR).free - _reserved(skip) - int(MIN_FREE_GB * 2**30)


def _no_room(need: float, room: float) -> str:
    return (f"There isn't room on the server for this one: it needs {_gb(need)} and only {_gb(max(0, room))} "
            f"can go before the disk drops under {MIN_FREE_GB:.0f} GB free.")


_UNSAFE = re.compile(r'[\x00-\x1f/\\:*?"<>|]+')


def _clean_name(s: str, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", _UNSAFE.sub(" ", s or "")).strip(" .")
    return s[:limit].strip(" .")


def folder_name(title: str, year: str, imdb: str) -> str:
    """'Title (Year) [imdbid-tt…]': Jellyfin matches the film by the id in the folder name."""
    t = _clean_name(title) or imdb
    return f"{t} ({year}) [imdbid-{imdb}]" if year else f"{t} [imdbid-{imdb}]"


def _file_name(name: str, imdb: str) -> str:
    base = _clean_name(name.rsplit("/", 1)[-1], 160)
    return base if _VIDEO_EXT.search(base) and not base.startswith(".") else f"{imdb}.mkv"


def _local_folder(path: str) -> str:
    """/media/movies-local/<folder>/<file> -> <folder>, or '' for anything else."""
    if not path.startswith(JF_LOCAL + "/"):
        return ""
    parts = path[len(JF_LOCAL) + 1:].split("/")
    return parts[0] if len(parts) >= 2 and parts[0] not in ("", ".", "..") else ""


def _managed(path: str, imdb: str) -> bool:
    """A folder this app made (so it may delete it): '… [imdbid-<this film>]'."""
    return bool(imdb) and _local_folder(path).endswith(f"[imdbid-{imdb}]")


def _is_local(path: str) -> bool:
    return path.startswith(JF_LOCAL + "/")


# ── Telling people ───────────────────────────────────────────────────────────
LIBRARY_URL = "/app/watch?library=downloaded"


def is_review(person: dict | None) -> bool:
    """An app-store review account (Zitadel metadata review=true): Watch is just the party
    for it, with no movie library, catalogue or adding."""
    tags = (person or {}).get("tags") or {}
    return str(tags.get("review") or person.get("review") or "").strip().lower() in ("1", "true", "yes") if person else False


def review_sub(sub: str) -> bool:
    try:
        return is_review(crcmz_identity.by_zitadel_id().get(sub))
    except Exception:  # noqa: BLE001
        return False


def _members() -> list[str]:
    """Every active person in the identity graph (Zitadel ids), review accounts aside."""
    try:
        people = crcmz_identity.people()
    except Exception:  # noqa: BLE001
        return []
    return sorted({p["zitadel_id"] for p in people if p.get("zitadel_id") and not p.get("is_bot") and not is_review(p)
                   and (not p.get("state") or p["state"] in ("USER_STATE_ACTIVE", "active"))})


def _film(r: dict) -> str:
    return f"{r['title']} ({r['year']})" if r.get("year") else r["title"]


# The squad's Mattermost channel for Watch: every add, every film that's ready and every
# party that starts is posted there with @channel, so the whole channel is alerted.
WATCH_CHANNEL = os.environ.get("WATCH_MM_CHANNEL", "watchparty")
PUBLIC_URL = "https://" + os.environ.get("PORTAL_PUBLIC_HOST", "app.crcmz.me")
_channel_id: str | None = None


def announce_channel(text: str) -> bool:
    """Post to the Watch channel (blocking; call from a thread). Best-effort."""
    global _channel_id
    if not WATCH_CHANNEL:
        return False
    try:
        import mattermost
        if not mattermost.available():
            return False
        _channel_id = _channel_id or mattermost.find_channel_id(WATCH_CHANNEL)
        if not _channel_id:
            logger.warning("movies: no Mattermost channel %r the bot is in", WATCH_CHANNEL)
            return False
        ok = mattermost.post_channel(_channel_id, text)
        logger.info("movies: posted to ~%s: %s", WATCH_CHANNEL, ok)
        return ok
    except Exception:  # noqa: BLE001
        logger.exception("movies: couldn't post to ~%s", WATCH_CHANNEL)
        return False


def _movie_link(r: dict) -> str:
    return f"{PUBLIC_URL}/app/watch?m={r['imdb']}"


async def _announce_added(r: dict) -> None:
    """Squad news, once a copy is on its way: "Zubair added Dune". Inbox and push for
    everyone but them; no WhatsApp or Mattermost DMs (it isn't a message to you)."""
    try:
        import notifications
        subs = [s for s in await asyncio.to_thread(_members) if s != r["sub"]]
        if not subs:
            return
        who = r["name"] or "Someone"
        notifications.route_in_background(
            "movies", f"{who} added {r['title']}",
            "It's on its way to the server. You'll hear when it's ready to watch.",
            url=LIBRARY_URL, only=subs, exclude=r["sub"], tag=f"movie-added-{r['imdb']}", dms=False)
    except Exception:  # noqa: BLE001
        logger.exception("movies: couldn't announce the add of %s", r["imdb"])
    who = r["name"] or "Someone"
    quality = f" ({r['quality']})" if r.get("quality") else ""
    await asyncio.to_thread(announce_channel, f"@channel 🎬 **{who}** added **{_film(r)}**{quality} to the "
                            f"Watch library. It's on its way; you'll hear when it's ready.\n{_movie_link(r)}")


async def _announce_ready(r: dict) -> None:
    """"Dune is ready to watch": inbox and push for everyone; a DM only for whoever added it."""
    try:
        import notifications
        title, body = f"{r['title']} is ready to watch", "It's in the Watch library. Start a party and press Play."
        others = [s for s in await asyncio.to_thread(_members) if s != r["sub"]]
        if others:
            notifications.route_in_background(
                "movies", title, body, url=LIBRARY_URL, only=others, tag=f"movie-ready-{r['imdb']}", dms=False)
        if r["sub"]:
            notifications.route_in_background(
                "movies", title, body, url=LIBRARY_URL, only=[r["sub"]], tag=f"movie-ready-{r['imdb']}",
                dm_text=f"🍿 {_film(r)}, the movie you added, is ready to watch in the Watch library. "
                        "Start a party and press Play.")
    except Exception:  # noqa: BLE001
        logger.exception("movies: couldn't announce %s", r["imdb"])
    by = f", added by {r['name']}" if r.get("name") else ""
    await asyncio.to_thread(announce_channel, f"@channel 🍿 **{_film(r)}** is ready to watch{by}. "
                            f"Open it and press Watch together:\n{_movie_link(r)}")


async def _announce_failed(r: dict) -> None:
    """Only the person who pressed Add hears that it didn't work, and why."""
    if not r["sub"]:
        return
    try:
        import notifications
        notifications.route_in_background(
            "movies", f"Couldn't add {r['title']}", r["error"] or "Something went wrong finding a copy.",
            url=f"/app/watch?m={r['imdb']}", only=[r["sub"]], tag=f"movie-failed-{r['imdb']}", dms=False)
    except Exception:  # noqa: BLE001
        logger.exception("movies: couldn't report the failed add of %s", r["imdb"])


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ── Adding a movie ───────────────────────────────────────────────────────────
_fetch_lock = asyncio.Lock()
_tasks: set[asyncio.Task] = set()
_finding: set[str] = set()   # adds whose copy is being looked for right now (in this process)


async def options(imdb: str) -> dict:
    """Which copies there are to add: the best 4K and the best 1080p (size, HDR), so the
    adder can pick when both exist. Cached for 10 minutes; nothing is added."""
    if not _IMDB.match(imdb or ""):
        raise HTTPException(400, "which movie?")
    if (hit := _cached(f"opts:{imdb}", 600)) is not None:
        return hit
    ranked = rank(await _torrentio(imdb))
    def best(tier: int) -> dict | None:
        c = next((x for x in ranked if x["tier"] == tier), None)
        return {"size_gb": round(c["size_gb"], 1), "hdr": bool(c.get("hdr")),
                "label": quality_label(c["tier"], bool(c.get("hdr")))} if c else None
    out = {"imdb": imdb, "4k": best(2160), "1080p": best(1080)}
    _cache[f"opts:{imdb}"] = (time.time(), out)
    return out


async def copies(imdb: str, limit: int = 8) -> dict:
    """The best copies of a film, best first, by name (the release), quality and size:
    what "Add" would pick (the first), and what else there is to pick or swap in."""
    if not _IMDB.match(imdb or ""):
        raise HTTPException(400, "which movie?")
    if (hit := _cached(f"copies:{imdb}", 600)) is None:
        hit = rank(await _torrentio(imdb))
        _cache[f"copies:{imdb}"] = (time.time(), hit)
    return {"imdb": imdb, "copies": [{"id": c["hash"], "release": c["release"][:200], "size_gb": round(c["size_gb"], 1),
                                      "label": quality_label(c["tier"], bool(c.get("hdr"))), "seeders": c.get("seeders") or 0}
                                     for c in hit[:max(1, min(limit, 20))]]}


_HASH_WANT = re.compile(r"^hash:[0-9a-fA-F]{40}$")

UNDO_S = 20   # a film shared to the app waits this long for an Undo before anything starts


async def add(sub: str, name: str, imdb: str, *, admin: bool = False, want: str = "", grace: float = 0) -> dict:
    """Add a film: the best copy, or `want` = '4k' / '1080p' when the adder picked one.
    `grace`: wait that long first (a film shared to the app, added without asking, can
    still be undone before Real-Debrid or the squad hear of it)."""
    if not _IMDB.match(imdb or ""):
        raise HTTPException(400, "which movie?")
    want = want if want in ("4k", "1080p") or _HASH_WANT.match(want or "") else ""
    if not TORBOX_TOKEN:
        raise HTTPException(503, "adding movies isn't set up yet")
    if time.time() < _tb_blocked_until:
        raise HTTPException(503, SERVER_BLOCKED)
    have = (await library_index()).get(imdb)
    if have:
        return {"imdb": imdb, "title": have["title"], "year": have["year"], "poster": have["poster"],
                "status": "ready", "progress": 100, "quality": have["quality"], "by": "", "error": "",
                "id": have["id"], "size_gb": 0, "at": 0}
    r = _row(imdb)
    if r and r["status"] != "failed":
        return _public(r)
    if not admin:
        with _conn() as db:
            n = db.execute("SELECT COUNT(*) FROM adds WHERE sub = ? AND created > ? AND migrate = 0",
                           (sub, time.time() - 86400)).fetchone()[0]
        if n >= ADDS_PER_DAY:
            raise HTTPException(429, f"that's {ADDS_PER_DAY} movies today. Try again tomorrow.")
    m = await meta(imdb)
    if not m:
        raise HTTPException(404, "that movie isn't in the catalogue")
    now = time.time()
    with _lock, _conn() as db:
        db.execute("""INSERT INTO adds (imdb, title, year, poster, sub, name, status, created, updated, want)
                      VALUES (?,?,?,?,?,?,'finding',?,?,?)
                      ON CONFLICT(imdb) DO UPDATE SET sub=excluded.sub, name=excluded.name, status='finding',
                        progress=0, error='', rd_id='', release='', quality='', size_gb=0, src_file='',
                        local_dir='', local_file='', bytes_total=0, bytes_done=0, migrate=0,
                        created=excluded.created, updated=excluded.updated, want=excluded.want""",
                   (imdb, m["title"], m["year"], m["poster"], sub, name[:80], now, now, want))
    row = _row(imdb)
    _spawn(fetch(imdb, grace))
    return _public(row)


async def replace(sub: str, name: str, imdb: str, copy_id: str, *, admin: bool = False) -> dict:
    """Swap the film's copy for another (one from copies()): the current one is removed
    (as Remove does: whoever added it, or an admin) and the picked one is added."""
    if not re.fullmatch(r"[0-9a-fA-F]{40}", copy_id or ""):
        raise HTTPException(400, "which copy?")
    card = next((c for c in await jellyfin_movies(refresh=True) if c["imdb"] == imdb), None)
    if card:
        await remove(sub, card["versions"][0]["id"], admin=admin)
        await jellyfin_movies(refresh=True)   # so the add below doesn't find the old copy "already in"
    elif (r := _row(imdb)) and r["status"] != "failed" and not (admin or r["sub"] == sub):
        raise HTTPException(403, "only the person who added it, or an admin, can change its copy")
    elif r:
        if r["rd_id"]:   # still on its way: its TorBox copy goes too
            tid = r["rd_id"].split(":")[0]
            await _tb_delete(tid)
        with _lock, _conn() as db:
            db.execute("DELETE FROM adds WHERE imdb = ?", (imdb,))
        _part(imdb).unlink(missing_ok=True)
    return await add(sub, name, imdb, admin=admin, want=f"hash:{copy_id}")


def dismiss_failed(sub: str, imdb: str, *, admin: bool = False) -> dict:
    """Clear an add that failed, so it stops showing in On the way. Whoever added it,
    or an admin. Nothing on Real-Debrid or the disk to clean: a failed add holds none."""
    r = _row(imdb or "")
    if not r:
        raise HTTPException(404, "nothing to remove")
    if r["status"] != "failed":
        raise HTTPException(409, "it isn't a failed add")
    if not (admin or r["sub"] == sub):
        raise HTTPException(403, "only the person who added it, or an admin, can remove it")
    with _lock, _conn() as db:
        db.execute("DELETE FROM adds WHERE imdb = ? AND status = 'failed'", (imdb,))
    logger.info("movies: failed add of %s cleared", imdb)
    return {"ok": True, "imdb": imdb}


def undo_add(sub: str, imdb: str) -> dict:
    """Undo an add that hasn't started (still in its grace period): as if it never was."""
    r = _row(imdb or "")
    if not r or r["sub"] != sub:
        raise HTTPException(404, "nothing to undo")
    if r["status"] != "finding" or time.time() - r["created"] > UNDO_S + 5:
        raise HTTPException(409, "it's already on its way: remove it from Movies once it's in")
    with _lock, _conn() as db:
        db.execute("DELETE FROM adds WHERE imdb = ? AND status = 'finding'", (imdb,))
    logger.info("movies: add of %s undone", imdb)
    return {"ok": True, "imdb": imdb}


def _after_tb() -> str:
    """Where an add goes once TorBox has the whole file."""
    return "copying" if local_on() else "adding"


async def fetch(imdb: str, grace: float = 0) -> None:
    """Find the best copy and start it on TorBox, then tell people how it went."""
    _finding.add(imdb)
    try:
        await _fetch_and_tell(imdb, grace)
    finally:
        _finding.discard(imdb)


async def _fetch_and_tell(imdb: str, grace: float) -> None:
    if grace:
        await asyncio.sleep(grace)
        if not _row(imdb):
            return   # undone
    await _fetch(imdb)
    r = _row(imdb)
    if not r:
        return
    if r["status"] == "failed":
        await _announce_failed(r)
    elif r["status"] != "finding":
        await _announce_added(r)


async def _fetch(imdb: str) -> None:
    """Find the best copy and start it on TorBox. One movie at a time."""
    async with _fetch_lock:
        try:
            ranked = rank(await _torrentio(imdb))
            if not ranked:
                _set(imdb, status="failed", error="No good copy of this one yet")
                return
            if local_on():
                # The disk guard: a 4K that would leave under MIN_FREE_GB free gives way to 1080p.
                room = _room(imdb)
                fits = [c for c in ranked if c["size_gb"] * 2**30 <= room]
                if not fits:
                    _set(imdb, status="failed", error=_no_room(min(c["size_gb"] for c in ranked) * 2**30, room))
                    return
                if len(fits) < len(ranked):
                    logger.info("movies: %s: %d copies too big for the disk (%s usable)", imdb,
                                len(ranked) - len(fits), _gb(room))
                ranked = fits
            fours = [c for c in ranked if c["tier"] == 2160]
            tens = [c for c in ranked if c["tier"] == 1080]
            # The adder picked a quality: only those copies (as many tries as usual).
            want = (_row(imdb) or {}).get("want") or ""
            if want.startswith("hash:"):
                # One copy picked by name ("Add this copy", "Replace with this copy").
                pick = [c for c in ranked if c["hash"].lower() == want[5:].lower()]
                if not pick:
                    _set(imdb, status="failed", error="That copy isn't available any more; pick another")
                    return
                fours, tens = ([pick[0]], []) if pick[0]["tier"] == 2160 else ([], [pick[0]])
            elif want == "1080p" and tens:
                fours = []
                tens = tens[:MAX_ADDS]
            elif want == "4k" and fours:
                fours = fours[:MAX_ADDS]
                tens = []
            # Up to MAX_ADDS copies: the best 4K ones, then the best 1080p. The first one Real-Debrid
            # takes is held (downloading) while the others are checked for a copy it already has;
            # a cached one wins and the held one is deleted. Never add, delete and re-add.
            plan = (fours[:TRY_4K] + tens[:1])[:MAX_ADDS] if not want else (fours + tens)[:MAX_ADDS]
            held = None
            for n, c in enumerate(plan):
                got = await _try_copy(c, keep=held is None)
                if got and got[1] == "downloaded":
                    if held:
                        await _tb_delete(held[1].split(":")[0])
                    _chosen(imdb, c, got[0], _after_tb())
                    return
                if got and held is None:
                    held = (c, got[0])
                if n == 0 and c.get("blocked") and await _we_are_blocked():
                    _set(imdb, status="failed", error=SERVER_BLOCKED)
                    return
            if held:
                _chosen(imdb, held[0], held[1], "downloading")
                return
            blocked = sum(1 for x in plan if x.get("blocked"))
            _set(imdb, status="failed", error=(
                "TorBox has the copies of this one blocked (a takedown claim). New releases often are; "
                "try again in a few days." if blocked else "TorBox couldn't get a copy"))
        except HTTPException as e:
            _set(imdb, status="failed", error=str(e.detail))
        except Exception:  # noqa: BLE001
            logger.exception("movies: fetching %s failed", imdb)
            _set(imdb, status="failed", error="Something went wrong finding a copy")


async def _we_are_blocked() -> bool:
    """The first copy was refused: is TorBox refusing this film, or us? Adds a public
    domain film once to find out (deleted straight away). If us, adds pause for a while."""
    global _tb_blocked_until
    try:
        added = await _tb("POST", "/api/torrents/createtorrent",
                          data={"magnet": f"magnet:?xt=urn:btih:{PROBE_HASH}"})
    except HTTPException as e:
        if e.status_code in (451, 502):
            _tb_blocked_until = time.time() + BLOCK_PAUSE_S
            logger.warning("movies: TorBox refuses every add from this server; pausing adds for %d h",
                           BLOCK_PAUSE_S // 3600)
            return True
        return False
    tid = (added or {}).get("torrent_id")
    if tid:
        await _tb_delete(tid)
    return False


def _chosen(imdb: str, c: dict, tid: str, status: str) -> None:
    logger.info("movies: %s -> %s (%s, %.1f GB, %s)", imdb, c["release"][:80], c["tier"], c["size_gb"], status)
    _set(imdb, status=status, rd_id=tid, release=c["release"][:200], quality=quality_label(c["tier"], c["hdr"]),
         size_gb=c["size_gb"], progress=100 if status == "adding" else 0)


# ── Copying it onto the server ───────────────────────────────────────────────
_wake = asyncio.Event()
_copy_fails: dict[str, int] = {}
COPY_TRIES = 5
_streamed: dict[str, float] = {}    # Jellyfin id -> last time a viewer fetched a piece of it


def _next_copy() -> dict | None:
    """The next film to copy: people's adds before the migration, oldest first."""
    with _conn() as db:
        r = db.execute("SELECT * FROM adds WHERE status = 'copying' ORDER BY migrate, created LIMIT 1").fetchone()
    return dict(r) if r else None


async def _source(r: dict) -> tuple[str, int, str]:
    """(download URL, bytes, file name) of the film's file on TorBox."""
    if not r["rd_id"]:
        raise _Refused("Lost track of its copy on TorBox")
    parts = r["rd_id"].split(":", 1)
    tid, file_id = parts[0], parts[1] if len(parts) > 1 else "0"
    # Verify the torrent is still complete
    info = await _tb("GET", "/api/torrents/mylist", params={"id": tid}) or {}
    if info.get("status") not in ("completed",) and not info.get("cached"):
        raise _Refused("TorBox doesn't have the whole file any more")
    files = info.get("files") or []
    # If we have a specific file_id stored, use it; otherwise pick the largest video
    want_name = r.get("src_file") or ""
    pick = next((f for f in files if str(f.get("id")) == file_id), None)
    if pick is None:
        vids = [f for f in files if _VIDEO_EXT.search(f.get("name") or "")]
        if want_name:
            pick = next((f for f in vids if f.get("name") == want_name), None)
        if pick is None:
            pick = max(vids, key=lambda f: f.get("size") or 0) if vids else (files[0] if files else None)
    if pick is None:
        raise _Refused("Its file isn't on TorBox any more")
    size = int(pick.get("size") or 0)
    fname = pick.get("name") or ""
    url = await _tb("GET", "/api/torrents/requestdl",
                    params={"token": TORBOX_TOKEN, "torrent_id": tid,
                            "file_id": str(pick["id"]), "zip_link": "false"})
    if not url or not isinstance(url, str):
        raise _Refused("TorBox wouldn't hand over the file")
    return url, size, fname


def _part(imdb: str) -> Path:
    return LOCAL_DIR / ".incoming" / f"{imdb}.part"


async def _download(url: str, part: Path, size: int, r: dict) -> str:
    """Append the rest of the file to `part`. Returns 'done', 'paused' (a person's add
    jumps the migration queue), 'gone' (removed meanwhile) or 'full' (the disk filled up)."""
    imdb = r["imdb"]
    done = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": _UA}
    if done:
        headers["Range"] = f"bytes={done}-"
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=True) as c:
        async with c.stream("GET", url, headers=headers) as resp:
            if done and resp.status_code == 200:
                done = 0        # the server ignored the range: start over
            elif resp.status_code not in (200, 206):
                raise httpx.HTTPStatusError(f"download answered {resp.status_code}", request=resp.request, response=resp)
            f = await asyncio.to_thread(open, part, "ab" if done else "wb")
            try:
                buf = bytearray()
                last = time.monotonic()
                async for chunk in resp.aiter_bytes(1 << 20):
                    buf += chunk
                    if len(buf) < CHUNK:
                        continue
                    await asyncio.to_thread(f.write, bytes(buf))
                    done += len(buf)
                    buf.clear()
                    if time.monotonic() - last < 2:
                        continue
                    last = time.monotonic()
                    _set(imdb, bytes_done=done, progress=round(done * 100 / size, 1) if size else 0)
                    now = _row(imdb)
                    if not now or now["status"] != "copying":
                        return "gone"
                    if r["migrate"] and (nxt := _next_copy()) and not nxt["migrate"]:
                        return "paused"
                    if _room(imdb) < size - done:
                        return "full"
                if buf:
                    await asyncio.to_thread(f.write, bytes(buf))
                    done += len(buf)
                await asyncio.to_thread(f.flush)
                await asyncio.to_thread(os.fsync, f.fileno())
            finally:
                await asyncio.to_thread(f.close)
    _set(imdb, bytes_done=done, progress=round(done * 100 / size, 1) if size else 0)
    return "done"


def _fail_copy(r: dict, msg: str) -> None:
    _part(r["imdb"]).unlink(missing_ok=True)
    _copy_fails.pop(r["imdb"], None)
    _set(r["imdb"], status="failed", error=msg)
    logger.warning("movies: copying %s%s failed: %s", r["title"], " (migration)" if r["migrate"] else "", msg)


async def copy_one(r: dict) -> str:
    """Copy one film from Real-Debrid onto the server's disk. Returns what happened."""
    imdb = r["imdb"]
    if not local_on():
        _set(imdb, status="adding", progress=100)
        return "no-disk"
    folder = r["local_dir"] or folder_name(r["title"], r["year"], imdb)
    # Already there (we were restarted between the rename and the save)?
    if r["local_file"] and r["bytes_total"]:
        final = LOCAL_DIR / folder / r["local_file"]
        if final.is_file() and final.stat().st_size == r["bytes_total"]:
            _set(imdb, status="adding", progress=100, bytes_done=r["bytes_total"], error="")
            return "done"
    try:
        url, size, name = await _source(r)
        part = _part(imdb)
        part.parent.mkdir(exist_ok=True)
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        room = _room(imdb)
        if size - have > room:
            _fail_copy(r, _no_room(size - have, room))
            return "full"
        fname = r["local_file"] or _file_name(name, imdb)
        _set(imdb, local_dir=folder, local_file=fname, bytes_total=size, bytes_done=have, error="",
             progress=round(have * 100 / size, 1) if size else 0)
        logger.info("movies: copying %s (%s, %s%s) onto the server", r["title"], _gb(size),
                    f"resuming at {_gb(have)}, " if have else "", "migration" if r["migrate"] else "add")
        out = await _download(url, part, size, r)
    except _Refused as e:
        _fail_copy(r, str(e))
        return "failed"
    except (httpx.HTTPError, HTTPException, OSError) as e:
        if not _row(imdb):
            _part(imdb).unlink(missing_ok=True)
            return "gone"
        n = _copy_fails[imdb] = _copy_fails.get(imdb, 0) + 1
        logger.warning("movies: copying %s hit a snag (%d/%d): %s", r["title"], n, COPY_TRIES,
                       getattr(e, "detail", None) or type(e).__name__)
        if n >= COPY_TRIES:
            _fail_copy(r, "The copy to the server kept failing")
            return "failed"
        return "retry"
    if out == "gone":
        _part(imdb).unlink(missing_ok=True)
        return out
    if out == "full":
        _fail_copy(r, _no_room(size, _room(imdb)))
        return out
    if out == "paused":
        logger.info("movies: pausing the migration of %s for someone's add", r["title"])
        return out
    got = part.stat().st_size
    if got != size:
        _fail_copy(r, f"The copy came out the wrong size ({got} of {size} bytes)")
        return "failed"
    dest = LOCAL_DIR / folder
    dest.mkdir(exist_ok=True)
    final = dest / fname
    os.replace(part, final)            # one rename: Jellyfin never sees half a file
    for p, mode in ((dest, 0o755), (final, 0o644)):
        try:
            os.chmod(p, mode)
            os.chown(p, LOCAL_UID, LOCAL_UID)
        except OSError:
            pass
    _copy_fails.pop(imdb, None)
    _set(imdb, status="adding", progress=100, bytes_done=size, error="")
    logger.info("movies: %s is on the server (%s)", r["title"], _gb(size))
    global _last_scan
    _last_scan = 0.0
    return "done"


async def copy_worker() -> None:
    """One copy at a time, for as long as the app runs. Picks up after a restart."""
    while True:
        wait = 10.0
        try:
            r = _next_copy()
            if r:
                out = await copy_one(r)
                wait = {"retry": 60.0, "done": 0.0, "paused": 0.0, "gone": 0.0}.get(out, 1.0)
                if out == "done":
                    await tick(force=True)
        except Exception:  # noqa: BLE001
            logger.exception("movies: the copy worker tripped")
            wait = 60.0
        if wait:
            _wake.clear()
            try:
                await asyncio.wait_for(_wake.wait(), wait)
            except asyncio.TimeoutError:
                pass


# ── Moving the films that are only on TorBox ─────────────────────────────────
async def migrate_existing() -> int:
    """Queue every film that's only on TorBox for a silent copy onto the server.
    Once: the flag lands in meta. Returns how many were queued."""
    if not (MIGRATE and TORBOX_TOKEN and local_on()):
        return 0
    with _conn() as db:
        if db.execute("SELECT 1 FROM meta WHERE key = 'migrated'").fetchone():
            return 0
    cards = await jellyfin_movies(refresh=True)
    if not cards:
        return 0    # Jellyfin had a blip; try again next start
    torrents = [t for t in await _tb("GET", "/api/torrents/mylist") or [] if isinstance(t, dict)]
    queued = 0
    now = time.time()
    for c in cards:
        if not c["imdb"] or any(_is_local(v["path"]) for v in c["versions"]) or not c["path"].startswith("/zurg/"):
            continue
        names = set(_rd_dir(c["path"])) - {""}
        torrent = next((t for t in torrents if t.get("name") in names and t.get("status") == "completed"), None)
        if not torrent:
            logger.warning("movies: migration: couldn't find %s on TorBox", c["title"])
            continue
        tid = str(torrent["id"])
        files = torrent.get("files") or []
        vids = [f for f in files if _VIDEO_EXT.search(f.get("name") or "")]
        pick = max(vids, key=lambda f: f.get("size") or 0) if vids else (files[0] if files else None)
        file_id = str(pick["id"]) if pick else "0"
        tid_ref = f"{tid}:{file_id}"
        fname = _rd_dir(c["path"])[1]
        with _lock, _conn() as db:
            if db.execute("SELECT 1 FROM adds WHERE imdb = ?", (c["imdb"],)).fetchone():
                db.execute("""UPDATE adds SET status='copying', migrate=1, rd_id=?, src_file=?, progress=0,
                              bytes_done=0, bytes_total=0, local_dir='', local_file='', error='', updated=?
                              WHERE imdb=?""", (tid_ref, fname, now, c["imdb"]))
            else:
                db.execute("""INSERT INTO adds (imdb, title, year, sub, name, status, rd_id, src_file, quality,
                              migrate, created, updated) VALUES (?,?,?,'','','copying',?,?,?,1,?,?)""",
                           (c["imdb"], c["title"], c["year"], tid_ref, fname, c["quality"], now, now))
        queued += 1
        logger.info("movies: migration: queued %s", c["title"])
    with _lock, _conn() as db:
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('migrated', ?)", (str(int(now)),))
    _wake.set()
    return queued


# ── Following adds until they're in Jellyfin ─────────────────────────────────
_last_tick = 0.0
_last_scan = 0.0


def pending() -> list[dict]:
    with _conn() as db:
        return [dict(r) for r in db.execute("SELECT * FROM adds WHERE status IN ('finding','downloading','adding')")]


async def _playing(ids: set[str]) -> bool:
    """Is anyone watching one of these Jellyfin items right now? Unsure counts as yes."""
    if any(time.time() - _streamed.get(i, 0) < 180 for i in ids):
        return True
    try:
        sessions = slap._ok(await slap._jf("GET", "/Sessions", params={"ActiveWithinSeconds": "300"})) or []
    except Exception:  # noqa: BLE001
        return True
    return any(((s.get("NowPlayingItem") or {}).get("Id") or "") in ids for s in sessions if isinstance(s, dict))


async def _tb_ids(versions: list[dict], rd_id: str = "") -> set[str]:
    """The TorBox torrents behind these Zurg versions (plus the one we added)."""
    want = {n for v in versions for n in _rd_dir(v["path"]) if n}
    # rd_id may be "tid:file_id" — extract just the tid
    base_tid = rd_id.split(":")[0] if rd_id else ""
    ids = {base_tid} if base_tid else set()
    if want:
        torrents = await _tb("GET", "/api/torrents/mylist") or []
        ids |= {str(t["id"]) for t in torrents if isinstance(t, dict) and t.get("name") in want}
    return ids


async def _settle(r: dict, card: dict, mine: dict) -> bool:
    """Jellyfin has the local copy: drop the TorBox one(s), so only the local one is left."""
    debrid = [v for v in card["versions"] if v["path"].startswith("/zurg/")]
    if debrid and await _playing({v["id"] for v in debrid}):
        logger.info("movies: %s is playing from TorBox; deleting it there later", r["title"])
        return False
    ids = await _tb_ids(debrid, r["rd_id"])
    for tid in ids:
        await _tb_delete(tid)
    now = time.time()
    with _lock, _conn() as db:
        db.executemany("INSERT OR REPLACE INTO removed (jf_id, ts) VALUES (?, ?)", [(v["id"], now) for v in debrid])
    _set(r["imdb"], status="ready", jf_id=mine["id"], progress=100, quality=card["quality"] or r["quality"], rd_id="")
    _cache.pop("jf:movies", None)
    logger.info("movies: %s is ready from the server's disk (%d TorBox copies deleted)", r["title"], len(ids))
    if debrid or ids:
        _spawn(_rescan_later())
    if not r["migrate"]:
        await _announce_ready(r)
    return True


async def tick(force: bool = False) -> int:
    """Move adds along. Returns how many became ready."""
    global _last_tick, _last_scan
    if not force and time.time() - _last_tick < 15:
        return 0
    _last_tick = time.time()
    rows = pending()
    if not rows:
        return 0
    ready = 0
    for r in rows:
        # Still "finding" with nothing looking: the app restarted mid-search. Look again.
        if r["status"] == "finding" and r["imdb"] not in _finding and time.time() - r["updated"] > UNDO_S + 30:
            logger.info("movies: resuming the search for %s after a restart", r["imdb"])
            _set(r["imdb"], status="finding")
            _spawn(fetch(r["imdb"]))
            continue
        if r["status"] == "downloading" and r["rd_id"]:
            try:
                tid = r["rd_id"].split(":")[0]
                info = await _tb("GET", "/api/torrents/mylist", params={"id": tid}) or {}
            except HTTPException:
                continue
            st = info.get("status")
            if st == "completed" or info.get("cached"):
                # Refresh file_id in case it wasn't set during the initial keep
                files = info.get("files") or []
                vids = [f for f in files if _VIDEO_EXT.search(f.get("name") or "")]
                pick = max(vids, key=lambda f: f.get("size") or 0) if vids else (files[0] if files else None)
                file_id = str(pick["id"]) if pick else r["rd_id"].split(":")[1] if ":" in r["rd_id"] else "0"
                _set(r["imdb"], rd_id=f"{tid}:{file_id}")
                nxt = _after_tb()
                _set(r["imdb"], status=nxt, progress=100 if nxt == "adding" else 0)
                _wake.set()
            elif st in ("error",):
                _set(r["imdb"], status="failed", error="TorBox couldn't finish the download")
            else:
                _set(r["imdb"], progress=float(info.get("download_present") or info.get("progress") or 0))
    adding = [r for r in pending() if r["status"] == "adding"]
    if not adding:
        return 0
    have = {m["imdb"]: m for m in await jellyfin_movies(refresh=True) if m["imdb"]}
    waiting = False
    for r in adding:
        hit = have.get(r["imdb"])
        if r["local_dir"]:
            mine = next((v for v in (hit or {}).get("versions", [])
                         if v["path"].startswith(f"{JF_LOCAL}/{r['local_dir']}/")), None)
            if mine:
                if await _settle(r, hit, mine):
                    ready += 1
                continue
        elif hit:
            _set(r["imdb"], status="ready", jf_id=hit["id"], quality=hit["quality"] or r["quality"])
            ready += 1
            if not r["migrate"]:
                await _announce_ready(r)
            continue
        waiting = True
        if time.time() - r["updated"] > ADDING_GIVE_UP_S:
            _set(r["imdb"], status="failed", error="Jellyfin didn't pick it up")
    # Zurg lists a new file within seconds, and the copy lands in one rename; Jellyfin needs telling.
    if waiting and time.time() - _last_scan > 60:
        _last_scan = time.time()
        try:
            await _rescan()
        except HTTPException as e:
            logger.info("movies: rescan failed: %s", e.detail)
    return ready


async def loop() -> None:
    await asyncio.sleep(30)
    _spawn(copy_worker())
    if MIGRATE:
        try:
            n = await migrate_existing()
            if n:
                logger.info("movies: migration: %d films to copy onto the server", n)
        except Exception as e:  # noqa: BLE001
            logger.warning("movies: migration couldn't start: %s", e)
    while True:
        try:
            if pending():
                await tick(force=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("movies: background pass failed: %s", e)
        await asyncio.sleep(20)


# ── What the page shows ──────────────────────────────────────────────────────
def _on_debrid(card: dict) -> bool:
    return any(v["path"].startswith("/zurg/") for v in card["versions"])


def _removable(card: dict) -> bool:
    return _on_debrid(card) or any(_managed(v["path"], card["imdb"]) for v in card["versions"])


async def library(sub: str = "", admin: bool = False) -> dict:
    cards = await jellyfin_movies()
    with _conn() as db:
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM adds WHERE status != 'ready' AND migrate = 0 AND updated > ? ORDER BY created DESC",
            (time.time() - 7 * 86400,))]
        added = {r["imdb"]: (r["name"], r["sub"]) for r in db.execute(
            "SELECT imdb, name, sub FROM adds WHERE status = 'ready' OR migrate = 1")}
    movies = []
    for c in cards:
        name, by_sub = added.get(c["imdb"], ("", ""))
        movies.append({**{k: v for k, v in c.items() if k not in ("path", "versions")}, "by": name,
                       "can_remove": _removable(c) and (admin or (bool(sub) and by_sub == sub))})
    return {"movies": movies, "adding": [_public(r) for r in rows], "can_add": bool(TORBOX_TOKEN)}


def _rd_dir(path: str) -> tuple[str, str]:
    """/zurg/movies/<torrent folder>/<file> -> (folder, file)."""
    parts = path.split("/")
    return (parts[3] if len(parts) > 4 else "", parts[-1])


def _rmtree(folder: str) -> bool:
    """Delete one folder directly under LOCAL_DIR, and nothing else."""
    p = LOCAL_DIR / folder
    if not folder or "/" in folder or folder in (".", "..") or p.resolve().parent != LOCAL_DIR.resolve():
        return False
    if p.is_dir():
        shutil.rmtree(p)
        return True
    return False


async def remove(sub: str, jf_id: str, *, admin: bool = False) -> dict:
    """Take a film out of the library: delete its TorBox copies and its folder on the
    server's disk. Returns how many copies went."""
    if not _JF_ID.match(jf_id or ""):
        raise HTTPException(404, "not found")
    card = next((c for c in await jellyfin_movies(refresh=True) if jf_id in {v["id"] for v in c["versions"]}), None)
    if not card:
        raise HTTPException(404, "that movie isn't in the library")
    row = _row(card["imdb"]) if card["imdb"] else None
    if not (admin or (row and row["sub"] == sub)):
        raise HTTPException(403, "only the person who added it, or an admin, can remove it")
    debrid = [v for v in card["versions"] if v["path"].startswith("/zurg/")]
    local = [v for v in card["versions"] if _managed(v["path"], card["imdb"])]
    if not debrid and not local:
        raise HTTPException(400, "this one is on the server's own disk, so it can't be removed here")
    ids = await _tb_ids(debrid, row["rd_id"] if row else "") if debrid or (row and row["rd_id"]) else set()
    if debrid and not ids and not local:
        raise HTTPException(404, "couldn't find its copy on TorBox")
    for tid in ids:
        await _tb_delete(tid)
    folders = {_local_folder(v["path"]) for v in local}
    gone = sum([await asyncio.to_thread(_rmtree, f) for f in sorted(folders)]) if local_on() else 0
    now = time.time()
    with _lock, _conn() as db:
        db.executemany("INSERT OR REPLACE INTO removed (jf_id, ts) VALUES (?, ?)",
                       [(v["id"], now) for v in debrid + local])
        if card["imdb"]:
            db.execute("DELETE FROM adds WHERE imdb = ?", (card["imdb"],))
    if card["imdb"]:
        _part(card["imdb"]).unlink(missing_ok=True)
    _cache.pop("jf:movies", None)
    logger.info("movies: %s removed %s (%d TorBox copies, %d folders on the server)",
                "admin" if admin and not (row and row["sub"] == sub) else "adder", card["title"], len(ids), gone)
    _spawn(_rescan_later())
    return {"title": card["title"], "removed": len(ids) + gone}


async def _rescan_later() -> None:
    """Once Zurg has dropped the deleted copies, Jellyfin can forget the film."""
    await asyncio.sleep(RESCAN_AFTER_S)
    try:
        await _rescan()
    except HTTPException as e:
        logger.info("movies: rescan after removing failed: %s", e.detail)


async def annotate(rows: list[dict]) -> list[dict]:
    """Catalogue rows + whether each is in the library or on its way."""
    have = await library_index()
    with _conn() as db:
        adds = {r["imdb"]: dict(r) for r in db.execute("SELECT * FROM adds")}
    out = []
    for r in rows:
        h, a = have.get(r["imdb"]), adds.get(r["imdb"])
        state = "ready" if h else (a["status"] if a and a["status"] != "ready" else "new")
        out.append({**r, "state": state, "id": h["id"] if h else None, "quality": (h or {}).get("quality") or "",
                    "progress": round(a["progress"], 1) if a else 0, "error": a["error"] if a and state == "failed" else ""})
    return out


def overview(limit: int = 20, query: str = "") -> dict:
    """For the assistant: what's in the movie library and what's on its way. No ids or subs."""
    limit = max(1, min(int(limit or 20), 100))
    words = [w for w in re.split(r"\W+", (query or "").lower()) if w]
    match = lambda t: all(w in (t or "").lower() for w in words)  # noqa: E731
    with _conn() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM adds ORDER BY created DESC")]
    added = [{"title": r["title"], "year": r["year"], "status": r["status"], "quality": r["quality"],
              "by": r["name"], "progress": round(r["progress"]),
              "on_server_disk": bool(r["local_dir"]) and r["status"] == "ready", "migrating": bool(r["migrate"]),
              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["created"]))}
             for r in rows if match(r["title"])][:limit]
    library_: list[dict] = []
    if slap.configured():
        try:
            r = httpx.get(f"{slap.JELLYFIN_URL}/Items", headers=slap._jf_headers(), timeout=15, params={
                "IncludeItemTypes": "Movie", "Recursive": "true", "SortBy": "DateCreated",
                "SortOrder": "Descending", "Fields": "MediaSources,ProviderIds", "Limit": "500"})
            seen: set[str] = set()
            for it in (r.json().get("Items") or []) if r.status_code == 200 else []:
                key = (it.get("ProviderIds") or {}).get("Imdb") or it.get("Name")
                if key in seen or not match(it.get("Name")):
                    continue
                seen.add(key)
                tier, hdr = _version(it)
                library_.append({"title": it.get("Name") or "", "year": str(it.get("ProductionYear") or ""),
                                 "quality": quality_label(tier, hdr) if tier >= 1080 else ""})
        except (httpx.HTTPError, ValueError) as e:
            logger.info("movies: overview couldn't list the library: %s", e)
    return {"library": library_[:limit], "library_total": len(library_), "added": added}


# ── Streaming ────────────────────────────────────────────────────────────────
def stream_url(jf_id: str) -> str:
    return f"{STREAM_PREFIX}{jf_id}/master.m3u8"


def _session_ids(sub: str, jf_id: str, gen: str = "") -> tuple[str, str]:
    """Per viewer, per film: their own transcode, so one person seeking doesn't stall the rest.
    `gen` (the player's Retry) asks for a brand-new one: the old one may have been stopped
    and restarted under the player, and its chunks no longer line up."""
    device = "crcmz-" + hashlib.sha256(f"dev:{sub}".encode()).hexdigest()[:20]
    play = hashlib.sha256(f"play:{sub}:{jf_id}:{int(time.time() // 21600)}{':' + gen if gen else ''}".encode()).hexdigest()[:32]
    return device, play


_STREAM_KEY = re.compile(r"^([0-9a-f]{32})(?:~(\d{1,10}))?$")


def stream_key(key: str) -> tuple[str, str]:
    """`<jellyfin id>` or `<jellyfin id>~<gen>` (a retried stream) → (id, gen). 404 on anything else."""
    m = _STREAM_KEY.match(key or "")
    if not m:
        raise HTTPException(404, "not found")
    return m.group(1), m.group(2) or ""


_TRANSCODE = {"VideoCodec": "h264", "AudioCodec": "aac", "VideoBitrate": "10000000", "AudioBitrate": "192000",
              "MaxWidth": "1920", "MaxHeight": "1080", "TranscodingMaxAudioChannels": "2",
              "SegmentContainer": "ts", "BreakOnNonKeyFrames": "true"}
_DROP = {"api_key", "apikey", "deviceid", "playsessionid"}


async def subtitles(jf_id: str) -> list[dict]:
    """A film's subtitles: [{index, label, lang, text}]. Text ones play as a WebVTT track
    (subtitle_vtt); image ones (PGS, VobSub) are burned into the viewer's own stream."""
    if not _JF_ID.match(jf_id or ""):
        raise HTTPException(404, "not found")
    if (hit := _cached(f"subs:{jf_id}", 3600)) is not None:
        return hit
    res = slap._ok(await slap._jf("GET", "/Items", params={"Ids": jf_id, "Fields": "MediaStreams"})) or {}
    it = (res.get("Items") or [{}])[0]
    out = []
    for st in it.get("MediaStreams") or []:
        if st.get("Type") != "Subtitle" or st.get("Index") is None:
            continue
        lang = str(st.get("Language") or "")
        label = str(st.get("DisplayTitle") or st.get("Title") or lang or "Subtitles")
        label = re.sub(r"\s*-\s*(PGSSUB|SUBRIP|ASS|SSA|DVDSUB|VOBSUB|MOV_TEXT|WEBVTT)\b", "", label, flags=re.I).strip(" -")
        out.append({"index": int(st["Index"]), "label": label[:60] or "Subtitles", "lang": lang,
                    "text": bool(st.get("IsTextSubtitleStream")), "forced": bool(st.get("IsForced"))})
    # English first, then the rest; forced-only tracks last.
    out.sort(key=lambda x: (x["forced"], x["lang"] not in ("eng", "en"), x["index"]))
    _cache[f"subs:{jf_id}"] = (time.time(), out)
    return out


def hls_request(sub: str, jf_id: str, path: str, query: str, gen: str = "") -> tuple[str, dict]:
    """The Jellyfin path and params for one HLS request from a viewer. Raises 404 on anything else."""
    if not _JF_ID.match(jf_id or "") or not _HLS_PATH.match(path or ""):
        raise HTTPException(404, "not found")
    device, play = _session_ids(sub, jf_id, gen)
    if path == "master.m3u8":
        params = {"MediaSourceId": jf_id, **_TRANSCODE}
        # A viewer who picked image subtitles (Blu-ray PGS) gets them drawn into their own
        # transcode: ?burn=<subtitle stream index>. Text subtitles are a separate track.
        burn = dict(parse_qsl(query or "")).get("burn", "")
        if burn.isdigit() and int(burn) < 100:
            params.update({"SubtitleStreamIndex": burn, "SubtitleMethod": "Encode"})
    else:
        params = {k: v for k, v in parse_qsl(query or "", keep_blank_values=True) if k.lower() not in _DROP}
    params.update({"DeviceId": device, "PlaySessionId": play})
    return f"/Videos/{jf_id}/{path}", params


def history_meta(url: str) -> dict:
    """Metadata for a library stream in watch history (sync; called from a thread)."""
    m = re.match(re.escape(STREAM_PREFIX) + r"([0-9a-f]{32})/", url or "")
    if not m or not slap.configured():
        return {}
    try:
        r = httpx.get(f"{slap.JELLYFIN_URL}/Items/{m.group(1)}", headers=slap._jf_headers(), timeout=10,
                      params={"Fields": "Overview,ProviderIds,Genres"})
        if r.status_code != 200:
            return {}
        it = r.json()
    except (httpx.HTTPError, ValueError):
        return {}
    return {"kind": "movie", "title": it.get("Name") or "", "year": str(it.get("ProductionYear") or "") or None,
            "description": ", ".join(it.get("Genres") or [])[:200], "overview": (it.get("Overview") or "")[:1200],
            "poster": f"/api/watch/movies/poster/{m.group(1)}", "genres": ", ".join(it.get("Genres") or []),
            "source": "jellyfin", "meta_url": ""}


# ── Streaming a film (one viewer's own transcode) ────────────────────────────
async def _open_source(jf_id: str) -> None:
    """Ask Jellyfin for PlaybackInfo before transcoding. Gelato items are stubs
    (gelato://stub/...) until this call resolves them to a real stream; without it
    ffmpeg can't open the input and every segment 500s."""
    users = await slap._jf_users()
    uid = next(iter(users.values()), {}).get("id", "")
    try:
        r = await slap._jf("POST", f"/Items/{jf_id}/PlaybackInfo", params={"UserId": uid}, json={"UserId": uid})
        if r.status_code >= 400:
            logger.warning("movies: PlaybackInfo for %s answered %s: %s", jf_id[:8], r.status_code, r.text[:200])
    except httpx.HTTPError as e:
        logger.warning("movies: PlaybackInfo for %s failed: %r", jf_id[:8], e)


async def serve_hls(sub: str, key: str, path: str, query: str, rewrite=None):
    """One HLS request (playlist or segment) for viewer `sub`. A private party's guest
    has no session: server.py's guest stream calls this with their guest id, and
    `rewrite` turns the playlist's relative links into its own (see watch_private)."""
    jf_id, gen = stream_key(key)
    jf_path, params = hls_request(sub, jf_id, path, query, gen)
    _streamed[jf_id] = time.time()   # so the migration never pulls a copy out from under a party
    # One line per playlist / segment, so a film that stops playing can be lined up
    # with the viewer's watch_diag timeline: who (sub), which transcode (play), how it went.
    t0 = time.monotonic()
    who = f"film={jf_id[:8]} sub={sub[-6:]} play={params.get('PlaySessionId', '')[:8]}"
    if path == "master.m3u8":
        await _open_source(jf_id)
    if path.endswith(".m3u8"):
        r = await slap._jf("GET", jf_path, params=params)
        if r.status_code >= 400:
            logger.warning("movies: jellyfin playlist %s answered %s %s: %s", path, r.status_code, who, r.text[:200])
            raise HTTPException(502, "the movie won't play right now")
        logger.info("movies.hls %s %s st=%s ms=%d", path, who, r.status_code, (time.monotonic() - t0) * 1000)
        content = rewrite(r.content.decode("utf-8", "replace")).encode() if rewrite else r.content
        return Response(content, media_type="application/vnd.apple.mpegurl", headers={"Cache-Control": "no-store"})
    seg = path.rsplit("/", 1)[-1]
    req = slap._client.build_request("GET", jf_path, params=params, headers=slap._jf_headers(),
                                     timeout=httpx.Timeout(20.0, read=180.0))
    try:
        r = await slap._client.send(req, stream=True)
    except httpx.HTTPError as e:
        logger.warning("movies: jellyfin segment %s failed %s after %dms: %r", seg, who, (time.monotonic() - t0) * 1000, e)
        raise HTTPException(502, "the movie won't play right now")
    if r.status_code >= 400:
        body = (await r.aread())[:200]
        await r.aclose()
        logger.warning("movies: jellyfin segment %s answered %s %s: %r", seg, r.status_code, who, body)
        raise HTTPException(502, "the movie won't play right now")
    first_ms = (time.monotonic() - t0) * 1000
    want = int(r.headers.get("content-length") or 0)

    async def body_logged():
        # Logged when the segment ends, however it ends: "cut" means the viewer (or the
        # network) dropped it before Jellyfin finished sending it.
        n, done = 0, False
        try:
            async for chunk in r.aiter_bytes():
                n += len(chunk)
                yield chunk
            done = True
        finally:
            ms = (time.monotonic() - t0) * 1000
            cut = not done or (want and n < want)
            (logger.warning if cut or n == 0 else logger.info)(
                "movies.seg %s %s st=%s bytes=%d%s first=%dms total=%dms%s", seg, who, r.status_code, n,
                f"/{want}" if want else "", first_ms, ms, " CUT" if cut else " EMPTY" if n == 0 else "")

    # Not cached: a chunk belongs to one run of one transcode, and a cached one from an
    # earlier run is exactly what broke Retry (it doesn't line up with the new run's).
    return StreamingResponse(body_logged(), media_type="video/mp2t", background=BackgroundTask(r.aclose),
                             headers={"Cache-Control": "no-store"})


# ── Routes ───────────────────────────────────────────────────────────────────
def build_router(get_session, is_admin) -> APIRouter:
    router = APIRouter(prefix="/api/watch/movies", tags=["movies"])

    def caller_sub(request: Request) -> str:
        sub = (get_session(request) or {}).get("sub")
        if not sub:
            raise HTTPException(401, "sign in to use the library")
        return sub

    def library_sub(request: Request) -> str:
        """The movie library itself: not for an app-store review account."""
        sub = caller_sub(request)
        if review_sub(sub):
            raise HTTPException(403, "movies_off")
        return sub

    @router.get("/library")
    async def library_get(request: Request):
        sub = library_sub(request)
        try:
            await tick()
        except HTTPException as e:
            logger.info("movies: couldn't check adds: %s", e.detail)
        return await library(sub, await is_admin(sub))

    @router.post("/remove")
    async def remove_post(request: Request):
        sub = library_sub(request)
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "expected JSON")
        jf_id = str((b or {}).get("id") or "") if isinstance(b, dict) else ""
        return await remove(sub, jf_id, admin=await is_admin(sub))

    @router.get("/home")
    async def home_get(request: Request, genre: str = ""):
        library_sub(request)
        return await home(genre)

    @router.get("/catalog")
    async def catalog_get(request: Request, kind: str = "popular", genre: str = "", skip: int = 0):
        library_sub(request)
        return {"results": await annotate(await catalog(kind, genre, skip)), "next": skip + PAGE}

    @router.get("/meta/{imdb}")
    async def details_get(imdb: str, request: Request):
        sub = library_sub(request)
        d = await details(imdb)
        state = (await annotate([d]))[0]
        lib = await library(sub, await is_admin(sub))
        card = next((m for m in lib["movies"] if m["imdb"] == imdb), None)
        adding = next((a for a in lib["adding"] if a["imdb"] == imdb), None)
        row = await asyncio.to_thread(_row, imdb)
        return {**state, "can_add": lib["can_add"], "by": (card or adding or {}).get("by", ""),
                "can_dismiss": bool(row and row["status"] == "failed" and (row["sub"] == sub or await is_admin(sub))),
                "can_remove": bool(card and card["can_remove"]), "library_quality": (card or {}).get("quality", ""),
                "adding": adding, "release": ((await asyncio.to_thread(_row, imdb)) or {}).get("release", "")}

    @router.get("/now")
    async def now_get(request: Request, room: str = "crcmz"):
        caller_sub(request)
        import watch as watch_mod
        room = watch_mod.canonical_room(room) or "crcmz"
        return now_playing(room)

    @router.get("/search")
    async def search_get(request: Request, q: str = ""):
        library_sub(request)
        return {"results": await annotate(await search(q))}

    @router.get("/popular")
    async def popular_get(request: Request):
        library_sub(request)
        return {"results": await annotate(await popular())}

    @router.post("/add")
    async def add_post(request: Request):
        sub = library_sub(request)
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "expected JSON")
        imdb = str((b or {}).get("imdb") or "") if isinstance(b, dict) else ""
        want = str((b or {}).get("quality") or "") if isinstance(b, dict) else ""
        person = (await asyncio.to_thread(crcmz_identity.by_zitadel_id)).get(sub) or {}
        name = person.get("display_name") or person.get("username") or "someone"
        # Shared to the app and added without asking: a short wait for Undo first.
        grace = UNDO_S if isinstance(b, dict) and b.get("from") == "share" else 0
        copy = str((b or {}).get("copy") or "") if isinstance(b, dict) else ""
        if re.fullmatch(r"[0-9a-fA-F]{40}", copy):
            want = f"hash:{copy}"
        return await add(sub, name, imdb, admin=await is_admin(sub), want=want, grace=grace)

    @router.get("/copies/{imdb}")
    async def copies_get(imdb: str, request: Request):
        """The best copies there are: the one Add picks first, and the others."""
        library_sub(request)
        return await copies(imdb)

    @router.post("/replace")
    async def replace_post(request: Request):
        """Swap a film's copy for another one. Body: {imdb, copy}."""
        sub = library_sub(request)
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "expected JSON")
        b = b if isinstance(b, dict) else {}
        person = (await asyncio.to_thread(crcmz_identity.by_zitadel_id)).get(sub) or {}
        name = person.get("display_name") or person.get("username") or "someone"
        return await replace(sub, name, str(b.get("imdb") or ""), str(b.get("copy") or ""), admin=await is_admin(sub))

    @router.post("/dismiss")
    async def dismiss_post(request: Request):
        """Clear a failed add from On the way. Body: {imdb}."""
        sub = library_sub(request)
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "expected JSON")
        imdb = str((b or {}).get("imdb") or "") if isinstance(b, dict) else ""
        return await asyncio.to_thread(dismiss_failed, sub, imdb, admin=await is_admin(sub))

    @router.post("/undo")
    async def undo_post(request: Request):
        """Undo a film shared to the app, in its first few seconds."""
        sub = library_sub(request)
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "expected JSON")
        return await asyncio.to_thread(undo_add, sub, str((b or {}).get("imdb") or "") if isinstance(b, dict) else "")

    @router.get("/options/{imdb}")
    async def options_get(imdb: str, request: Request):
        """The 4K and 1080p copies there are, for "Add 4K / Add 1080p"."""
        library_sub(request)
        return await options(imdb)

    @router.get("/poster/{jf_id}")
    async def poster(jf_id: str, request: Request):
        caller_sub(request)
        if not _JF_ID.match(jf_id):
            raise HTTPException(404, "not found")
        r = await slap._jf("GET", f"/Items/{jf_id}/Images/Primary", params={"maxWidth": "400", "quality": "85"})
        if r.status_code != 200:
            raise HTTPException(404, "no poster")
        return Response(r.content, media_type=r.headers.get("content-type", "image/jpeg"),
                        headers={"Cache-Control": "private, max-age=86400"})

    @router.get("/subs/{jf_id}")
    async def subs_get(jf_id: str, request: Request):
        caller_sub(request)
        return await subtitles(jf_id)

    @router.get("/subs/{jf_id}/{index}.vtt")
    async def subs_vtt(jf_id: str, index: int, request: Request):
        caller_sub(request)
        if not _JF_ID.match(jf_id) or not 0 <= index < 100:
            raise HTTPException(404, "not found")
        if not any(x["index"] == index and x["text"] for x in await subtitles(jf_id)):
            raise HTTPException(404, "no text subtitles there")
        r = await slap._jf("GET", f"/Videos/{jf_id}/{jf_id}/Subtitles/{index}/0/Stream.vtt")
        if r.status_code != 200:
            raise HTTPException(502, "those subtitles won't load right now")
        return Response(r.content, media_type="text/vtt", headers={"Cache-Control": "private, max-age=86400"})

    @router.post("/keepalive")
    async def keepalive(request: Request):
        """A paused viewer's player, every 20 s: keep their transcode. Jellyfin stops one
        nobody has asked for a chunk of in a minute, and the one it starts on resume
        doesn't line up with what the player has buffered (the movie errors out)."""
        sub = caller_sub(request)
        body = await request.json()
        jf_id, gen = stream_key(f"{body.get('id') or ''}{'~' + str(body['gen']) if body.get('gen') else ''}")
        _, play = _session_ids(sub, jf_id, gen)
        r = await slap._jf("POST", "/Sessions/Playing/Ping", params={"playSessionId": play})
        if r.status_code >= 400:
            logger.warning("movies: keepalive for film=%s play=%s answered %s", jf_id[:8], play[:8], r.status_code)
        return {"ok": r.status_code < 400}

    @router.get("/stream/{key}/{path:path}")
    async def stream(key: str, path: str, request: Request):
        return await serve_hls(caller_sub(request), key, path, request.url.query)

    return router


__all__ = ["add", "annotate", "build_router", "remove", "configured", "copy_one", "copy_worker", "fetch", "folder_name",
           "hls_request", "history_meta", "library", "local_on", "loop", "migrate_existing", "overview", "popular", "rank",
           "search", "serve_hls", "stream_url", "tick"]
