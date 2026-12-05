#!/usr/bin/env python3
"""Enforces the convention: every data store is reachable through a tool.

This is the test that makes `.claude/skills/crcmz-mcp-tool/SKILL.md` stick. The
documented rule is "new data store -> new assistant tool -> automatically exposed
over MCP", and a rule with no check is a rule that lapses -- the app already grew
store-first once, which is why the identity graph had to be retrofitted onto
`whatsapp_messages` after the fact.

So: scrape every `/data/...` path literal out of the source, and require each one
to appear in STORES below with the tool that exposes it. Adding a store without
touching this file fails the test with the skill's name in the message.

`None` is a legitimate answer -- some paths are not user-visible data (a token
cache, a video work queue). It just has to be a *decision*, written down with the
reason, rather than an omission nobody noticed.

Plain asserts, no pytest. This one needs no app deps, so it runs on the host:

    python3 tests/test_mcp_coverage.py
"""

import os
import re
import sys
from pathlib import Path

REPO = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, str(REPO))

FAILED: list[str] = []
PASSED = 0

SKILL = ".claude/skills/crcmz-mcp-tool/SKILL.md"

# store path -> the assistant tool(s) that expose it, or None with a reason.
STORES: dict[str, list[str] | None] = {
    "/data/wa_blocks.db": None,  # admin-only: Neutered Mode roster (wa_neuter.py); a neutered member could ask who's listed
    "/data/wa_link.db": None,   # one-time WhatsApp link codes; the link itself is the wa_names tag
    "/data/whatsapp.db": ["whatsapp_stats", "whatsapp_search", "whatsapp_members",
                          "whatsapp_activity", "whatsapp_words", "whatsapp_emojis",
                          "whatsapp_awards", "whatsapp_response_times",
                          "person_profile"],
    "/data/clips.db": ["recent_clips", "person_profile"],
    # Live stream analysis: the on/off switch, the proxy's samples, Muse's records.
    "/data/stream_analysis.db": ["stream_analysis_status", "stream_sessions", "stream_samples",
                                 "stream_sample_image", "stream_analysis_records",
                                 "stream_analysis_summary"],
    "/data/giveaway.db": ["giveaway_status"],
    "/data/vip_invites.db": ["vip_invites_recent"],
    "/data/assistant_facts.db": ["squad_facts", "person_profile"],
    "/data/soundboard.json": ["soundboard_buttons"],
    "/data/soundboard_personal.json": ["soundboard_buttons", "person_profile"],
    # The audio soundboard (/app/sounds): the clips are WAV files mirrored to the PS5
    # audio Pi, and the board file only holds their order, labels and who added them.
    "/data/audio-sounds": None,          # the clip audio itself; not something to read out
    "/data/audio-board.json": None,      # order/labels of those clips (the app's own UI)
    "/data/audio-deck.json": None,       # which clip sits on which stream-deck key
    "/data/sound-images": None,          # the clips' tile pictures; artwork, nothing to read out
    "/data/ragnaros-profiles": None,     # the stream deck's page files, mounted for writing
    "/data/ragnaros-icons": None,        # generated key icons
    "/data/users": ["squad_members", "squad_roster", "person_profile"],
    "/data/game_history.db": ["games_played", "game_sessions", "person_profile",
                              "platform_overview"],

    "/data/memory.db": ["memory_search", "memory_get", "memory_context",
                        "memory_status"],

    "/data/coach_reviews.db": ["coach_reviews"],
    "/data/ig_posts.db":       ["ig_clips_recent"],
    "/data/agent_tasks.db":    ["task_list"],
    "/data/montage_records.db": ["montage_records", "month_clips"],
    "/data/wa_reactions.db":   ["whatsapp_clip_reactions"],
    "/data/video_uploads.db":  ["pending_video_uploads"],
    "/data/push.db":           ["push_notifications_log"],
    "/data/fcm.db":            ["push_notifications_log"],  # Android app phones (no tokens)
    # Firebase service account that sends Android rings. A secret, never exposed.
    "/data/fcm_service_account.json": None,
    "/data/apns_key.p8": None,   # the APNs signing key (iOS pushes): a credential, never exposed
    "/data/trips.db": ["trip_summary"],
    "/data/trip_media": None,    # trip receipts and moment photos; the summary tool covers the trip itself
    "/data/live.db": None,       # Live Activity push tokens, lock-screen choices, Hide per session:
                                 # device tokens, never exposed; what's live is already the watch/huddle tools
    "/data/notifications.db":  ["notification_inbox"],
    # The VAPID private key that signs push requests. A secret, never exposed.
    "/data/vapid_private.pem": None,
    "/data/video_uploads_staging": None,  # half-finished chunked uploads, swept
                                          # after 6h; the finished video lives in
                                          # video_uploads.db + the clip store.
    "/data/app_events.db":    ["app_events_list"],
    "/data/watchparty_events.db": ["watchparty_events_list"],
    "/data/watch_history.db": ["watch_history"],
    "/data/watch_diag.db": ["watch_diagnostics"],
    "/data/watch_private.db": ["watch_private_parties"],  # metadata only: no links, guests or chat
    "/data/watch/private_party.key": None,  # HMAC key for private party links and guest passes; a secret
    "/data/meeting_notes.db": ["huddle_meeting_notes", "huddle_meeting_get"],
    "/data/slap_thumbs.db": ["slap_thumbs"],
    "/data/slap_discover.db": ["slap_discover"],
    "/data/movies.db": ["movie_library"],
    "/data/tournaments.db": ["tournament_list", "tournament_bracket", "tourney_leaderboard", "tourney_player_stats"],
    "/data/mcp_tokens.db": None,  # personal MCP bearer tokens: credentials, never exposed
    "/data/tourney_shots": None,  # raw score screenshots; their readings surface via the tourney tools
    "/data/slap_playlists.json": None,  # which Zitadel id made a Slap playlist, only
                                        # used to allow edits; the playlists themselves
                                        # are served by slap_library_search.

    "/data/mm_tokens.db": None,         # Mattermost OAuth access/refresh tokens.
                                       # Same rule as mcp_user_tokens — tokens
                                       # must never be readable through a tool.

    "/data/mcp_user_tokens.db": None,   # OAuth token state for per-user MCP access.
                                       # Internal auth DB — no tool should ever
                                       # read tokens, codes, or audit rows.

    # Deliberately not exposed:
    "/data/assistant_chat.db": None,   # the bot's own transcripts. person_profile
                                       # reports a count; the text is nobody
                                       # else's business.
    "/data/psn_tokens.json": None,     # live PSN access/refresh tokens. Must never
                                       # be readable through a tool.
    "/data/feedback_digests": None,    # weekly aggregate markdown, by game with no
                                       # player identities; Muse pulls the files over
                                       # SSH, so there is nothing for a tool to add.
    "/data/psn_ai_seen.json": None,    # dedupe cursor, not content.
    "/data/mcp_calls.db": None,        # the MCP call log itself. Operational
                                       # telemetry, not squad data, and exposing
                                       # "who called what when" over the same
                                       # endpoint it records would let a caller
                                       # watch the other callers. Read it locally.
    "/data/coach_prefs.json": None,    # one member's own notification choice for AI
                                       # Coach (group/dm/off). A UI setting, not squad
                                       # data, and surfacing whether somebody wants
                                       # DMs to everyone holding the shared read token
                                       # is not warranted. The reviews themselves are
                                       # exposed via coach_reviews and
                                       # coach_player_profile.
    "/data/video_jobs.db": None,       # internal clip-forwarding work queue.
    "/data/clips": None,               # the media files themselves; clips.db is
                                       # the queryable index.
    "/data/watch": None,               # WatchParty room state, owned by the other
                                       # repo (see the watch-party notes).
}

_PATH_RE = re.compile(r"""["'](/data/[A-Za-z0-9_./-]+)["']""")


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


def discovered_stores() -> dict[str, set[str]]:
    """Every /data path literal in the top-level source, mapped to its files."""
    found: dict[str, set[str]] = {}
    for py in sorted(REPO.glob("*.py")):
        for path in _PATH_RE.findall(py.read_text()):
            found.setdefault(path, set()).add(py.name)
    return found


def main():
    import assistant

    print("mcp coverage")
    found = discovered_stores()
    registered = set(assistant.tool_names())

    def every_store_is_accounted_for():
        unknown = {p: sorted(f) for p, f in found.items() if p not in STORES}
        assert not unknown, (
            f"new data store(s) with no entry in STORES: {unknown}. Read {SKILL}: "
            "add an @tool() in assistant.py so the bot and MCP can see it, then "
            "list it here. If it genuinely should not be exposed, map it to None "
            "with the reason."
        )
    check("every /data store is declared", every_store_is_accounted_for)

    def named_tools_exist():
        for path, tools in STORES.items():
            for t in tools or []:
                assert t in registered, (
                    f"{path} claims tool {t!r}, which is not registered in "
                    f"assistant.py -- it was renamed or removed, so that store is "
                    f"now invisible. Registered: {sorted(registered)}"
                )
    check("every claimed tool is actually registered", named_tools_exist)

    def stale_entries_removed():
        # A store listed here but gone from the source means this file is drifting
        # and its guarantees are worth less than they look.
        gone = [p for p in STORES if p not in found]
        assert not gone, f"STORES lists paths no longer in the source: {gone}"
    check("no stale store entries", stale_entries_removed)

    def secrets_are_not_exposed():
        # The two stores holding live credentials must never gain a tool, however
        # convenient it seems at the time.
        for path in ("/data/psn_tokens.json", "/data/fcm_service_account.json"):
            assert STORES[path] is None, f"{path} must not be exposed through a tool"
    check("credential stores stay unexposed", secrets_are_not_exposed)

    def mcp_mirrors_the_registry():
        # The other half of the promise: a registered tool is an MCP tool, with no
        # second list to maintain.
        import mcp_server
        mcp_names = {t["name"] for t in mcp_server._tools()}
        assert mcp_names == registered, (
            f"MCP and the assistant registry disagree: "
            f"only in MCP {sorted(mcp_names - registered)}, "
            f"only in assistant {sorted(registered - mcp_names)}"
        )
    check("MCP exposes exactly the assistant registry", mcp_mirrors_the_registry)

    def person_tools_use_the_graph():
        # Cheap guard against the mistake that cost the most here: matching people
        # by display name instead of going through the identity graph.
        src = (REPO / "soundboard.py").read_text()
        assert "crcmz_identity" in src, \
            "soundboard.py must resolve people through crcmz_identity"
        assert "display_name ==" not in src, \
            "soundboard.py looks like it matches people by display name"
    check("person lookups go through the identity graph", person_tools_use_the_graph)

    print(f"\n{PASSED} passed, {len(FAILED)} failed")
    if FAILED:
        for f in FAILED:
            print(f"  - {f}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
