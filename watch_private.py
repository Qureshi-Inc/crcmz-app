"""Private Watch Parties: a party only the host's link gets into.

The clan's party is the one shared room (`crcmz`). A private one is its own room,
"p-" + 24 random characters, made when a member starts it. It has an invite link,
/app/watch/join?i=<invite>, that works until the host ends the party, 24 hours at most.

* Anyone with the link who is signed in joins as themselves. They are remembered as a
  member of that party, so a reconnect or the Movies home finds it again without the link.
* Anyone else is a guest: they type a name and get a guest pass, an HMAC-signed
  {room, guest id, name, expiry} held in an HttpOnly cookie. Every guest endpoint checks
  the pass *and* that the party is still on, so ending it cuts every guest off at once.
  A guest watches, chats and joins the call; the WatchParty server ignores their play,
  pause, seek and "put this on" (the ticket says `guest: true`).

The invite is derived from the room with a key that only this process has, so the host
can show the link again after a reload and nothing secret is stored: the table keeps
only its sha256 (to look a link up). Rows are keyed by the host's Zitadel id; a guest is
not a person in the identity graph, just a name they typed, kept for the host's list.

Private parties stay out of everything clan-wide: the "party is on" announcement, the
Movies home's now-playing, the chat archive and the bot's live room tools.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import string
import threading
import time
from pathlib import Path

import watch as watch_mod

logger = logging.getLogger(__name__)

DB_PATH = Path(os.environ.get("WATCH_PRIVATE_DB", "/data/watch_private.db"))
_KEY_FILE = Path(os.environ.get("WATCH_PRIVATE_KEY_FILE", "/data/watch/private_party.key"))

TTL_S = 24 * 3600            # a link works for a day at most
MAX_LIVE_PER_HOST = 3        # parties one member can have going at once
MAX_GUESTS = 25              # guest passes per party (each join with the link is one)
ROOM_PREFIX = "p-"
_ROOM_RE = re.compile(r"^p-[a-z0-9]{20,40}$")
_INVITE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_ALPHABET = string.ascii_lowercase + string.digits

_lock = threading.Lock()       # writes to the store
_key_lock = threading.Lock()   # first read of the key (taken inside _lock, so its own)
_key: bytes | None = None


class PartyError(Exception):
    """A refusal with a message the person can read (and an HTTP status)."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ── Storage ──────────────────────────────────────────────────────────────────
def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init() -> None:
    with _lock, _conn() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS parties (
                room        TEXT PRIMARY KEY,
                host_sub    TEXT NOT NULL,
                host_name   TEXT NOT NULL DEFAULT '',
                invite_hash TEXT NOT NULL UNIQUE,
                created     REAL NOT NULL,
                expires     REAL NOT NULL,
                ended       REAL
            );
            CREATE INDEX IF NOT EXISTS parties_host ON parties(host_sub);
            CREATE TABLE IF NOT EXISTS members (
                room   TEXT NOT NULL,
                sub    TEXT NOT NULL,
                joined REAL NOT NULL,
                PRIMARY KEY (room, sub)
            );
            CREATE TABLE IF NOT EXISTS guests (
                id     TEXT PRIMARY KEY,
                room   TEXT NOT NULL,
                name   TEXT NOT NULL,
                joined REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS guests_room ON guests(room);
            """
        )


def _secret() -> bytes:
    """This feature's own HMAC key (not the session secret): made on first use, 0600."""
    global _key
    if _key:
        return _key
    with _key_lock:
        if _key:
            return _key
        env = os.environ.get("WATCH_PRIVATE_KEY", "").strip()
        if env:
            _key = hashlib.sha256(env.encode()).digest()
            return _key
        _KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        if not _KEY_FILE.exists():
            fd = os.open(_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32))
        _key = _KEY_FILE.read_bytes()[:32]
        if len(_key) < 32:
            raise RuntimeError("private party key file is too short")
        return _key


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def invite_for(room: str) -> str:
    """The party's invite token. Derived, so the host can always show it again."""
    return _b64(hmac.new(_secret(), f"invite\0{room}".encode(), hashlib.sha256).digest()[:24])


def is_private(room: str | None) -> bool:
    return bool(room) and bool(_ROOM_RE.match(room))


def _live(row: sqlite3.Row | None, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return bool(row) and not row["ended"] and row["expires"] > now


def _party(row: sqlite3.Row, *, guests: int | None = None) -> dict:
    return {"room": row["room"], "host_sub": row["host_sub"], "host_name": row["host_name"],
            "created": row["created"], "expires": row["expires"], "ended": row["ended"],
            **({"guests": guests} if guests is not None else {})}


# ── Parties ──────────────────────────────────────────────────────────────────
def create(host_sub: str, host_name: str, now: float | None = None) -> dict:
    """Start a private party. Returns {room, invite, expires}."""
    if not host_sub:
        raise PartyError(401, "sign in to start a party")
    now = time.time() if now is None else now
    with _lock, _conn() as db:
        live = db.execute("SELECT COUNT(*) FROM parties WHERE host_sub = ? AND ended IS NULL AND expires > ?",
                          (host_sub, now)).fetchone()[0]
        if live >= MAX_LIVE_PER_HOST:
            raise PartyError(429, f"You already have {live} private parties going. End one first.")
        room = ROOM_PREFIX + "".join(secrets.choice(_ALPHABET) for _ in range(24))
        invite = invite_for(room)
        db.execute("INSERT INTO parties (room, host_sub, host_name, invite_hash, created, expires) VALUES (?,?,?,?,?,?)",
                   (room, host_sub, watch_mod.sanitize_display_name(host_name), _sha(invite), now, now + TTL_S))
    logger.info("watch private: party %s started by %s", room[:8], host_sub[-6:])
    return {"room": room, "invite": invite, "expires": now + TTL_S}


def get(room: str, now: float | None = None) -> dict | None:
    """The party, if it's still on (not ended, not past its 24 hours)."""
    if not is_private(room):
        return None
    with _conn() as db:
        row = db.execute("SELECT * FROM parties WHERE room = ?", (room,)).fetchone()
    return _party(row) if _live(row, now) else None


def by_invite(invite: str, now: float | None = None) -> dict | None:
    if not _INVITE_RE.match(invite or ""):
        return None
    with _conn() as db:
        row = db.execute("SELECT * FROM parties WHERE invite_hash = ?", (_sha(invite),)).fetchone()
    if not _live(row, now) or not hmac.compare_digest(invite_for(row["room"]), invite):
        return None
    return _party(row)


def is_host(room: str, sub: str) -> bool:
    p = get(room)
    return bool(p and sub and p["host_sub"] == sub)


def admit(room: str, sub: str, invite: str = "", now: float | None = None) -> dict:
    """May this signed-in member be in this party? The host and anyone who came in
    with the link before; a valid link now makes them a member. Raises PartyError."""
    p = get(room, now)
    if not p:
        raise PartyError(404, "This private party has ended.")
    if p["host_sub"] == sub:
        return p
    with _conn() as db:
        known = db.execute("SELECT 1 FROM members WHERE room = ? AND sub = ?", (room, sub)).fetchone()
    if known:
        return p
    if invite and (q := by_invite(invite, now)) and q["room"] == room:
        with _lock, _conn() as db:
            db.execute("INSERT OR IGNORE INTO members (room, sub, joined) VALUES (?,?,?)",
                       (room, sub, time.time() if now is None else now))
        return p
    raise PartyError(403, "This is a private party. Ask the host for the link.")


def may_join(room: str, sub: str) -> bool:
    try:
        admit(room, sub)
        return True
    except PartyError:
        return False


def end(room: str, sub: str, *, admin: bool = False, now: float | None = None) -> bool:
    """End it (the host, or an admin). True if it was on."""
    p = get(room, now)
    if not p:
        return False
    if p["host_sub"] != sub and not admin:
        raise PartyError(403, "Only the host can end this party.")
    with _lock, _conn() as db:
        db.execute("UPDATE parties SET ended = ? WHERE room = ? AND ended IS NULL",
                   (time.time() if now is None else now, room))
    logger.info("watch private: party %s ended by %s", room[:8], "admin" if p["host_sub"] != sub else "host")
    return True


def mine(sub: str, now: float | None = None) -> list[dict]:
    """The private parties this member hosts or has joined that are still on, newest first."""
    now = time.time() if now is None else now
    with _conn() as db:
        rows = db.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM guests g WHERE g.room = p.room) AS n_guests
               FROM parties p LEFT JOIN members m ON m.room = p.room AND m.sub = ?
               WHERE p.ended IS NULL AND p.expires > ? AND (p.host_sub = ? OR m.sub IS NOT NULL)
               ORDER BY p.created DESC""", (sub, now, sub)).fetchall()
    return [_party(r, guests=r["n_guests"]) for r in rows]


def live_rooms(now: float | None = None) -> set[str]:
    now = time.time() if now is None else now
    with _conn() as db:
        return {r[0] for r in db.execute("SELECT room FROM parties WHERE ended IS NULL AND expires > ?", (now,))}


# ── Guests ───────────────────────────────────────────────────────────────────
def guest_name(raw: object) -> str:
    """What the room calls a guest: their name, marked, so nobody passes for a clan member."""
    base = watch_mod.sanitize_display_name(raw)
    base = re.sub(r"\s*\(guest\)\s*$", "", base, flags=re.I).strip()[:32].strip()
    if not base or base.lower() in ("viewer", "guest"):
        raise PartyError(400, "Type the name everyone will see.")
    return f"{base} (guest)"


def add_guest(invite: str, raw_name: object, now: float | None = None) -> tuple[dict, dict]:
    """A guest comes in with the link. Returns (party, guest {id, name})."""
    now = time.time() if now is None else now
    p = by_invite(invite, now)
    if not p:
        raise PartyError(404, "This link doesn't work any more. The party may have ended.")
    name = guest_name(raw_name)
    with _lock, _conn() as db:
        n = db.execute("SELECT COUNT(*) FROM guests WHERE room = ?", (p["room"],)).fetchone()[0]
        if n >= MAX_GUESTS:
            raise PartyError(429, "This party is full.")
        gid = secrets.token_urlsafe(12)
        db.execute("INSERT INTO guests (id, room, name, joined) VALUES (?,?,?,?)", (gid, p["room"], name, now))
    logger.info("watch private: guest joined party %s", p["room"][:8])
    return p, {"id": gid, "name": name}


def mint_pass(room: str, guest: dict, expires: float) -> str:
    body = _b64(json.dumps({"r": room, "g": guest["id"], "n": guest["name"], "e": int(expires)},
                           separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), f"pass\0{body}".encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_pass(token: str | None, now: float | None = None) -> dict | None:
    """A guest pass → {room, id, name, party} while the party is still on; None otherwise."""
    if not token or token.count(".") != 1 or len(token) > 600:
        return None
    body, sig = token.split(".")
    want = _b64(hmac.new(_secret(), f"pass\0{body}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want, sig):
        return None
    try:
        d = json.loads(_unb64(body))
    except (ValueError, TypeError):
        return None
    now = time.time() if now is None else now
    if not isinstance(d, dict) or not isinstance(d.get("e"), int) or d["e"] <= now:
        return None
    p = get(str(d.get("r") or ""), now)
    if not p:
        return None
    return {"room": p["room"], "id": str(d.get("g") or ""), "name": str(d.get("n") or "Guest"), "party": p}


def guest_viewer(room: str, gid: str) -> str:
    """The guest's opaque viewer id: never collides with a member's (different issuer)."""
    return watch_mod.viewer_id(f"crcmz-guest:{room}", gid)


# ── For the assistant / MCP (no chat, no guest names, no links) ──────────────
def summary(limit: int = 20, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    limit = max(1, min(int(limit or 20), 50))
    with _conn() as db:
        rows = db.execute(
            """SELECT p.*, (SELECT COUNT(*) FROM guests g WHERE g.room = p.room) AS n_guests,
                      (SELECT COUNT(*) FROM members m WHERE m.room = p.room) AS n_members
               FROM parties p ORDER BY p.created DESC LIMIT ?""", (limit,)).fetchall()
    out = []
    for r in rows:
        out.append({
            "host": r["host_name"], "host_zitadel_id": r["host_sub"],
            "started_at": int(r["created"]), "expires_at": int(r["expires"]),
            "ended_at": int(r["ended"]) if r["ended"] else None,
            "live": _live(r, now), "members_joined": r["n_members"], "guests_joined": r["n_guests"],
        })
    return {"parties": out, "live": sum(1 for p in out if p["live"])}


# ── A guest's film stream ────────────────────────────────────────────────────
GUEST_HLS = "/api/watch/guest/hls"


def rewrite_playlist(text: str, key: str) -> str:
    """Jellyfin's playlists link their parts relatively (main.m3u8?…, hls1/main/0.ts?…),
    which only works under /api/watch/movies/stream/<key>/. A guest can only reach the
    one exact path GUEST_HLS (the auth gate opens exact paths, never prefixes), so every
    link becomes GUEST_HLS?k=<key>&p=<part>&q=<its query>."""
    from urllib.parse import urlencode

    def link(uri: str) -> str:
        uri = uri.strip()
        if not uri or "://" in uri or uri.startswith("/"):
            return uri
        path, _, q = uri.partition("?")
        return f"{GUEST_HLS}?" + urlencode({"k": key, "p": path, **({"q": q} if q else {})})

    out = []
    for line in text.splitlines():
        if line and not line.startswith("#"):
            out.append(link(line))
        else:
            out.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{link(m.group(1))}"', line))
    return "\n".join(out) + "\n"
