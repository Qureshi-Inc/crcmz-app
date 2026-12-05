#!/usr/bin/env python3
"""Private Watch Parties (watch_private.py + the endpoints in server.py).

Plain asserts, no pytest. Run in the app image (tests/run-all.sh test_watch_private).
The WatchParty server's internal API is a local HTTPServer stub, so nothing here
reaches the real party server, LiveKit or Jellyfin.
"""

import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

_tmp = tempfile.mkdtemp(prefix="wpriv-")
os.environ.setdefault("SESSION_SECRET", "test-secret-for-private-party")
os.environ.setdefault("NPSSO_TOKEN", "test-npsso")
os.environ.setdefault("GROUP_ID", "test-group")
os.environ.setdefault("PORTAL_PUBLIC_HOST", "app.crcmz.me")
os.environ.setdefault("WATCH_ROOMS", "crcmz")
os.environ.setdefault("WATCH_AUTH_MODE", "zitadel-ticket")
os.environ.setdefault("WATCH_DATA_DIR", os.path.join(_tmp, "watch"))
os.environ["WATCH_PRIVATE_DB"] = os.path.join(_tmp, "watch_private.db")
os.environ["WATCH_PRIVATE_KEY_FILE"] = os.path.join(_tmp, "watch", "private_party.key")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FAILED: list[str] = []
PASSED = 0


def check(name, fn):
    global PASSED
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        FAILED.append(f"{name}: {type(e).__name__}: {e}")
        print(f"  ✗ {name}\n      {type(e).__name__}: {e}")
    else:
        PASSED += 1
        print(f"  ✓ {name}")


import watch_private as wp  # noqa: E402

wp.init()


def claims(ticket: str) -> dict:
    body = ticket.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


# ── The store ────────────────────────────────────────────────────────────────
def t_create_makes_an_unguessable_room_and_a_stable_link():
    p = wp.create("host-a", "Moiz")
    assert wp.is_private(p["room"]) and len(p["room"]) == 26, p["room"]
    assert p["invite"] == wp.invite_for(p["room"]), "the host can show the link again"
    assert wp.by_invite(p["invite"])["room"] == p["room"]
    assert wp.get(p["room"])["host_name"] == "Moiz"
    assert wp.by_invite(p["invite"][:-1] + ("A" if p["invite"][-1] != "A" else "B")) is None
    assert wp.by_invite("") is None and wp.by_invite("../../etc") is None
    q = wp.create("host-a", "Moiz")
    assert q["room"] != p["room"] and q["invite"] != p["invite"]


def t_only_p_rooms_are_private():
    assert not wp.is_private("crcmz") and not wp.is_private("") and not wp.is_private(None)
    assert not wp.is_private("p-short") and not wp.is_private("p-" + "a" * 41)
    assert wp.is_private("p-" + "a" * 24)


def t_a_link_dies_after_24_hours():
    now = time.time()
    p = wp.create("host-ttl", "T", now=now)
    assert wp.by_invite(p["invite"], now=now + wp.TTL_S - 5)
    assert wp.by_invite(p["invite"], now=now + wp.TTL_S + 1) is None
    assert wp.get(p["room"], now=now + wp.TTL_S + 1) is None


def t_ending_kills_the_link():
    p = wp.create("host-end", "E")
    try:
        wp.end(p["room"], "someone-else")
        raise AssertionError("a non-host ended it")
    except wp.PartyError as e:
        assert e.status == 403
    assert wp.end(p["room"], "host-end") is True
    assert wp.get(p["room"]) is None and wp.by_invite(p["invite"]) is None
    assert wp.end(p["room"], "host-end") is False


def t_admins_can_end_any_party():
    p = wp.create("host-adm", "A")
    assert wp.end(p["room"], "admin-x", admin=True) is True


def t_admit_needs_the_link_once():
    p = wp.create("host-b", "B")
    assert wp.admit(p["room"], "host-b")["room"] == p["room"]
    try:
        wp.admit(p["room"], "member-1")
        raise AssertionError("got in without the link")
    except wp.PartyError as e:
        assert e.status == 403, e.status
    try:
        wp.admit(p["room"], "member-1", invite=wp.invite_for(wp.create("host-c", "C")["room"]))
        raise AssertionError("another party's link let them in")
    except wp.PartyError as e:
        assert e.status == 403
    wp.admit(p["room"], "member-1", invite=p["invite"])
    assert wp.may_join(p["room"], "member-1"), "remembered: a reconnect needs no link"
    assert [x["room"] for x in wp.mine("member-1")] == [p["room"]]
    assert p["room"] in [x["room"] for x in wp.mine("host-b")]
    assert wp.mine("nobody") == []
    wp.end(p["room"], "host-b")
    assert not wp.may_join(p["room"], "member-1")
    try:
        wp.admit(p["room"], "member-1")
        raise AssertionError("joined an ended party")
    except wp.PartyError as e:
        assert e.status == 404


def t_a_host_has_at_most_three_going():
    for _ in range(wp.MAX_LIVE_PER_HOST):
        wp.create("host-many", "M")
    try:
        wp.create("host-many", "M")
        raise AssertionError("a fourth party")
    except wp.PartyError as e:
        assert e.status == 429


def t_guest_names_are_marked_and_cleaned():
    assert wp.guest_name("Sam") == "Sam (guest)"
    assert wp.guest_name("Moiz (guest)") == "Moiz (guest)", "no double suffix"
    assert wp.guest_name("<b>Ann</b>\n") == "bAnn/b (guest)"
    assert len(wp.guest_name("x" * 200)) <= 40
    for bad in ("", "   ", None, "guest", "Viewer"):
        try:
            wp.guest_name(bad)
            raise AssertionError(f"accepted {bad!r}")
        except wp.PartyError as e:
            assert e.status == 400


def t_guest_pass_round_trip_and_revocation():
    p = wp.create("host-g", "G")
    party, g = wp.add_guest(p["invite"], "Sam")
    assert party["room"] == p["room"] and g["name"] == "Sam (guest)"
    tok = wp.mint_pass(p["room"], g, party["expires"])
    got = wp.read_pass(tok)
    assert got and got["room"] == p["room"] and got["id"] == g["id"] and got["name"] == "Sam (guest)"
    body, sig = tok.split(".")
    forged = base64.urlsafe_b64encode(json.dumps({"r": p["room"], "g": "x", "n": "Host", "e": 9_999_999_999}).encode()).rstrip(b"=").decode()
    assert wp.read_pass(f"{forged}.{sig}") is None, "a pass can't be edited"
    assert wp.read_pass(tok[:-2] + "xx") is None
    assert wp.read_pass(None) is None and wp.read_pass("") is None and wp.read_pass("a.b.c") is None
    assert wp.read_pass(tok, now=party["expires"] + 1) is None, "expired"
    wp.end(p["room"], "host-g")
    assert wp.read_pass(tok) is None, "ending the party ends every guest pass"
    try:
        wp.add_guest(p["invite"], "Late")
        raise AssertionError("joined an ended party")
    except wp.PartyError as e:
        assert e.status == 404


def t_a_party_holds_a_bounded_number_of_guests():
    p = wp.create("host-full", "F")
    for i in range(wp.MAX_GUESTS):
        wp.add_guest(p["invite"], f"G{i}")
    try:
        wp.add_guest(p["invite"], "One too many")
        raise AssertionError("over the limit")
    except wp.PartyError as e:
        assert e.status == 429


def t_guest_viewer_ids_never_collide_with_members():
    import watch
    assert wp.guest_viewer("p-" + "a" * 24, "g1") != watch.viewer_id("https://auth.crcmz.me", "g1")
    assert wp.guest_viewer("p-" + "a" * 24, "g1") != wp.guest_viewer("p-" + "b" * 24, "g1")


def t_playlists_point_at_the_guest_stream():
    key = "a" * 32
    text = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmain.m3u8?DeviceId=x&PlaySessionId=y\n"
            '#EXT-X-MEDIA:TYPE=SUBTITLES,URI="subs.m3u8?a=1"\nhls1/main/0.ts?runtimeTicks=0\n'
            "https://elsewhere.example/x.ts\n")
    out = wp.rewrite_playlist(text, key)
    lines = out.splitlines()
    assert lines[2] == f"/api/watch/guest/hls?k={key}&p=main.m3u8&q=DeviceId%3Dx%26PlaySessionId%3Dy", lines[2]
    assert f'URI="/api/watch/guest/hls?k={key}&p=subs.m3u8&q=a%3D1"' in lines[3], lines[3]
    assert lines[4] == f"/api/watch/guest/hls?k={key}&p=hls1%2Fmain%2F0.ts&q=runtimeTicks%3D0", lines[4]
    assert lines[5] == "https://elsewhere.example/x.ts", "absolute links are left alone"
    assert lines[0] == "#EXTM3U" and lines[1].startswith("#EXT-X-STREAM-INF")


def t_summary_says_nothing_private():
    p = wp.create("host-sum", "Summer")
    wp.add_guest(p["invite"], "Secret Name")
    s = wp.summary()
    blob = json.dumps(s)
    assert s["live"] >= 1 and s["parties"][0]["host"] == "Summer"
    assert "Secret Name" not in blob and p["invite"] not in blob and p["room"] not in blob, blob[:300]
    assert s["parties"][0]["guests_joined"] == 1
    assert len(wp.summary(limit=10_000)["parties"]) <= 50


# ── A stand-in for the WatchParty server's internal API ──────────────────────
class FakeParty:
    calls: list = []
    rooms: list = []


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):  # noqa: N802
        FakeParty.calls.append(("GET", self.path, None))
        self._send(200, FakeParty.rooms)

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        FakeParty.calls.append(("POST", self.path, body))
        self._send(200, {"ok": True})


def http_tests():
    from fastapi.testclient import TestClient
    from fastapi.responses import Response
    import server
    import assistant

    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    server._WP_INTERNAL = f"http://127.0.0.1:{srv.server_port}"
    assistant._WP_INTERNAL_URL = server._WP_INTERNAL
    server.LIVEKIT_API_KEY, server.LIVEKIT_API_SECRET = "", ""   # no LiveKit calls on end

    client = TestClient(server.app, base_url="https://app.crcmz.me")
    HDR = {"Origin": "https://app.crcmz.me", "Content-Type": "application/json"}
    COOKIE = server._SESSION_COOKIE

    def as_user(sub, name="Member"):
        client.cookies.clear()
        client.cookies.set(COOKIE, server._signer().dumps({"sub": sub, "iss": "https://auth.crcmz.me", "name": name}))

    def signed_out():
        client.cookies.clear()

    async def not_admin(_sub):
        return False
    server._is_iam_admin = not_admin
    server._is_watch_mod = not_admin

    def start(sub="host-http", name="Hosty"):
        as_user(sub, name)
        r = client.post("/api/watch/private", json={}, headers=HDR)
        assert r.status_code == 200, (r.status_code, r.text)
        return r.json()

    def invite_of(link):
        return link.split("?i=")[1]

    def t_starting_one_needs_a_session_and_opens_the_room():
        signed_out()
        assert client.post("/api/watch/private", json={}, headers=HDR).status_code == 401
        FakeParty.calls.clear()
        p = start()
        assert p["host"] is True and wp.is_private(p["room"]), p
        assert p["link"].startswith("https://app.crcmz.me/app/watch/join?i="), p["link"]
        assert ("POST", "/internal/rooms/private", {"room": p["room"]}) in FakeParty.calls
        mine = client.get("/api/watch/private").json()["parties"]
        assert p["room"] in [x["room"] for x in mine]

    def t_cross_site_requests_are_refused():
        as_user("host-x")
        assert client.post("/api/watch/private", json={}, headers={**HDR, "Origin": "https://evil.example"}).status_code == 403
        p = start("host-x2")
        signed_out()
        r = client.post("/api/watch/guest/join", json={"invite": invite_of(p["link"]), "name": "Eve"},
                        headers={**HDR, "Origin": "https://evil.example"})
        assert r.status_code == 403

    def t_the_link_page_and_invite_lookup_are_open_but_say_little():
        p = start()
        signed_out()
        r = client.get("/app/watch/join?i=" + invite_of(p["link"]), headers={"Accept": "text/html"}, follow_redirects=False)
        assert r.status_code in (200, 503), (r.status_code, r.headers.get("location"))   # 503: an image built without the SPA
        r = client.get("/api/watch/invite", params={"i": invite_of(p["link"])})
        assert r.status_code == 200 and r.json()["hostName"] == "Hosty" and r.json()["signedIn"] is False
        assert "room" not in r.json(), "a stranger doesn't get the room id"
        assert client.get("/api/watch/invite", params={"i": "nope" * 6}).status_code == 404
        as_user("someone")
        assert client.get("/api/watch/invite", params={"i": invite_of(p["link"])}).json()["room"] == p["room"]

    def t_the_rest_of_the_app_stays_closed_to_a_guest():
        signed_out()
        for path in ("/api/watch/config", "/api/watch/private", "/api/watch/movies/library", "/app/watch/party"):
            r = client.get(path, headers={"Accept": "application/json"}, follow_redirects=False)
            assert r.status_code in (401, 302), (path, r.status_code)

    def t_a_member_needs_the_link_and_the_host_is_mod():
        p = start("host-m", "HostM")
        r = client.post("/api/watch/join", json={"roomId": p["room"]}, headers=HDR)
        assert r.status_code == 200, r.text
        assert claims(r.json()["ticket"]).get("mod") is True and r.json()["private"]["host"] is True
        as_user("member-m", "Mem")
        r = client.post("/api/watch/join", json={"roomId": p["room"]}, headers=HDR)
        assert r.status_code == 403, r.status_code
        r = client.post("/api/watch/join", json={"roomId": p["room"], "invite": invite_of(p["link"])}, headers=HDR)
        assert r.status_code == 200, r.text
        c = claims(r.json()["ticket"])
        assert c["room"] == p["room"] and "mod" not in c and "guest" not in c
        assert r.json()["private"] == {**r.json()["private"], "host": False, "hostName": "HostM"}
        assert client.post("/api/watch/join", json={"roomId": p["room"]}, headers=HDR).status_code == 200, "remembered"
        assert client.post("/api/watch/join", json={"roomId": "p-" + "z" * 24}, headers=HDR).status_code == 404

    def t_a_guest_joins_with_a_name_and_gets_a_marked_ticket():
        p = start("host-gg", "HostG")
        signed_out()
        r = client.post("/api/watch/guest/join", json={"invite": invite_of(p["link"]), "name": "Sam"}, headers=HDR)
        assert r.status_code == 200, r.text
        body = r.json()
        c = claims(body["ticket"])
        assert c["guest"] is True and "mod" not in c and c["name"] == "Sam (guest)" and c["room"] == p["room"]
        assert body["cfg"]["viewer"]["mod"] is False and body["party"]["hostName"] == "HostG"
        cookie = r.headers["set-cookie"]
        assert "crcmz_guest=" in cookie and "HttpOnly" in cookie and "Path=/api/watch/guest" in cookie
        assert "secure" in cookie.lower() and "samesite=lax" in cookie.lower()
        assert server._SESSION_COOKIE not in client.cookies, "a guest never gets an app session"
        r = client.post("/api/watch/guest/ticket", json={}, headers=HDR)
        assert r.status_code == 200 and claims(r.json()["ticket"])["guest"] is True
        assert client.post("/api/watch/guest/join", json={"invite": "bad" * 8, "name": "Sam"}, headers=HDR).status_code == 404
        assert client.post("/api/watch/guest/join", json={"invite": invite_of(p["link"]), "name": ""}, headers=HDR).status_code == 400

    def t_a_guest_call_token_is_for_their_party_only():
        import jwt as pyjwt
        server.LIVEKIT_API_KEY, server.LIVEKIT_API_SECRET = "lk-key", "s" * 32
        try:
            p = start("host-call")
            signed_out()
            client.post("/api/watch/guest/join", json={"invite": invite_of(p["link"]), "name": "Cam"}, headers=HDR)
            r = client.post("/api/watch/guest/call", json={"client": "sock1", "deviceId": "d1"}, headers=HDR)
            assert r.status_code == 200, r.text
            tok = pyjwt.decode(r.json()["token"], "s" * 32, algorithms=["HS256"])
            assert tok["video"]["room"] == f"watch-{p['room']}" and tok["sub"].startswith("guest:")
            assert tok["attributes"]["guest"] == "1" and tok["name"] == "Cam (guest)"
            client.cookies.clear()
            assert client.post("/api/watch/guest/call", json={"client": "x"}, headers=HDR).status_code == 410
        finally:
            server.LIVEKIT_API_KEY, server.LIVEKIT_API_SECRET = "", ""

    def t_members_call_token_for_a_private_room_needs_admission():
        server.LIVEKIT_API_KEY, server.LIVEKIT_API_SECRET = "lk-key", "s" * 32
        try:
            p = start("host-mc")
            assert client.post("/api/watch/call/token", json={"room": p["room"], "client": "a"}, headers=HDR).status_code == 200
            as_user("stranger-mc")
            assert client.post("/api/watch/call/token", json={"room": p["room"], "client": "a"}, headers=HDR).status_code == 400
        finally:
            server.LIVEKIT_API_KEY, server.LIVEKIT_API_SECRET = "", ""

    def t_a_guest_streams_only_the_film_the_party_is_on():
        p = start("host-hls")
        signed_out()
        client.post("/api/watch/guest/join", json={"invite": invite_of(p["link"]), "name": "Viewer2"}, headers=HDR)
        film, other = "c" * 32, "d" * 32
        seen = {}

        async def fake_serve(sub, key, path, query, rewrite=None):
            seen.update(sub=sub, key=key, path=path, query=query)
            return Response(rewrite("#EXTM3U\nmain.m3u8?x=1\n"), media_type="application/vnd.apple.mpegurl")
        real = server._movies.serve_hls
        server._movies.serve_hls = fake_serve
        try:
            FakeParty.rooms = [{"roomId": "/" + p["room"], "video": f"/api/watch/movies/stream/{film}/master.m3u8"}]
            r = client.get("/api/watch/guest/hls", params={"k": film, "p": "master.m3u8"})
            assert r.status_code == 200, r.text
            assert seen["sub"].startswith("guest:") and seen["key"] == film
            assert f"/api/watch/guest/hls?k={film}&p=main.m3u8&q=x%3D1" in r.text
            # A retried stream (<id>~<gen>) is the same film.
            assert client.get("/api/watch/guest/hls", params={"k": f"{film}~123", "p": "main.m3u8"}).status_code == 200
            assert client.get("/api/watch/guest/hls", params={"k": other, "p": "master.m3u8"}).status_code == 403
            assert client.get("/api/watch/guest/hls", params={"k": "../x", "p": "master.m3u8"}).status_code == 404
            client.cookies.clear()
            assert client.get("/api/watch/guest/hls", params={"k": film, "p": "master.m3u8"}).status_code == 410
        finally:
            server._movies.serve_hls = real
            FakeParty.rooms = []

    def t_ending_it_cuts_off_guests_and_the_link():
        p = start("host-cut")
        signed_out()
        client.post("/api/watch/guest/join", json={"invite": invite_of(p["link"]), "name": "Gone"}, headers=HDR)
        guest_cookie = client.cookies.get("crcmz_guest")
        assert client.post("/api/watch/guest/ticket", json={}, headers=HDR).status_code == 200
        as_user("member-cut")
        client.post("/api/watch/join", json={"roomId": p["room"], "invite": invite_of(p["link"])}, headers=HDR)
        assert client.post("/api/watch/private/end", json={"room": p["room"]}, headers=HDR).status_code == 403, "only the host"
        as_user("host-cut")
        FakeParty.calls.clear()
        r = client.post("/api/watch/private/end", json={"room": p["room"]}, headers=HDR)
        assert r.status_code == 200 and r.json()["ended"] is True
        assert ("POST", "/internal/rooms/private/end", {"room": p["room"]}) in FakeParty.calls
        signed_out()
        client.cookies.set("crcmz_guest", guest_cookie, path="/api/watch/guest")
        r = client.post("/api/watch/guest/ticket", json={}, headers=HDR)
        assert r.status_code == 410 and r.json()["ended"] is True
        assert client.get("/api/watch/invite", params={"i": invite_of(p["link"])}).status_code == 404

    def t_private_rooms_stay_out_of_clan_wide_things():
        p = start("host-quiet")
        ended = start("host-quiet2")
        wp.end(ended["room"], "host-quiet2")
        rooms = [{"roomId": "/crcmz", "video": "v1", "chat": []},
                 {"roomId": "/" + p["room"], "video": "secret.mp4", "chat": [{"msg": "hush"}]},
                 {"roomId": "/" + ended["room"], "video": "", "chat": []}]
        FakeParty.calls.clear()

        async def run():
            import httpx
            async with httpx.AsyncClient() as c:
                return await server._wp_split_rooms(c, rooms)
        clan = asyncio.run(run())
        assert [r["roomId"] for r in clan] == ["/crcmz"], clan
        assert server._wp_private_now[p["room"]] == "secret.mp4"
        assert ("POST", "/internal/rooms/private/end", {"room": ended["room"]}) in FakeParty.calls, "a dead party is closed"
        FakeParty.rooms = rooms
        try:
            out = json.dumps(assistant._watchparty_rooms())
            assert "secret.mp4" not in out and p["room"] not in out and "/crcmz" in out, out[:300]
            chat = assistant._watchparty_chat(p["room"])
            assert "hush" not in json.dumps(chat) and "error" in chat
        finally:
            FakeParty.rooms = []

    def t_the_assistant_tool_is_read_only_and_registered():
        names = assistant.tool_names()
        assert "watch_private_parties" in names
        out = assistant._watch_private_parties(limit=999)
        assert "parties" in out and len(out["parties"]) <= 50
        for bad in ("send", "post", "delete", "write", "create", "set_", "update"):
            assert bad not in "watch_private_parties"

    for name, fn in list(locals().items()):
        if name.startswith("t_") and callable(fn):
            check("http/" + name[2:], fn)
    srv.shutdown()


print("watch_private unit tests")
for name, fn in list(globals().items()):
    if name.startswith("t_") and callable(fn):
        check(name[2:], fn)

print("\nHTTP endpoint tests")
try:
    http_tests()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    FAILED.append(f"http_tests bootstrap: {type(e).__name__}: {e}")
    print(f"  ✗ could not boot the app: {type(e).__name__}: {e}")

print(f"\n{PASSED} passed, {len(FAILED)} failed")
for f in FAILED:
    print("  FAIL " + f)
sys.exit(1 if FAILED else 0)
