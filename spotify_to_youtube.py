#!/usr/bin/env python3
"""
Copy a Spotify playlist to a new YouTube playlist.

For each Spotify track, it searches YouTube Music, scores every candidate on
  - how close its length is to the Spotify track (the main signal),
  - how well the title and artist match,
  - penalties for "live", "remix", "sped up", etc. unless the Spotify title has them,
and picks the best one.

Searching uses ytmusicapi (no API quota). Only creating the playlist and adding
videos uses the YouTube Data API, which costs 50 quota units per added video
(default daily quota 10,000, so about 195 songs per day). Progress is saved, so
if you hit the quota you can rerun the same command tomorrow and it picks up
where it left off.

Usage:
  python spotify_to_youtube.py <spotify playlist url or id> --dry-run   # match only, write CSV
  python spotify_to_youtube.py <spotify playlist url or id>             # match + build playlist
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path

# ---------------------------------------------------------------- tuning

# Words that usually mean "wrong version" unless the Spotify title has them too.
UNWANTED = [
    "live", "remix", "cover", "karaoke", "instrumental", "sped up", "speed up",
    "slowed", "reverb", "nightcore", "8d", "acoustic", "extended", "mashup",
    "bass boosted", "1 hour", "reaction", "tutorial",
]
DURATION_GRACE = 3      # seconds of difference treated as a perfect length match
DURATION_FALLOFF = 45   # seconds of difference at which the length score hits 0
LOW_CONFIDENCE = 0.6    # matches scoring below this are flagged in the CSV

YT_SCOPES = ["https://www.googleapis.com/auth/youtube"]


# ---------------------------------------------------------------- spotify

def spotify_client():
    import spotipy
    from spotipy.oauth2 import SpotifyOAuth

    for var in ("SPOTIPY_CLIENT_ID", "SPOTIPY_CLIENT_SECRET"):
        if not os.environ.get(var):
            sys.exit(f"Set {var} (from your app at developer.spotify.com/dashboard).")
    os.environ.setdefault("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
    return spotipy.Spotify(auth_manager=SpotifyOAuth(
        scope="playlist-read-private playlist-read-collaborative",
        cache_path=".spotify_token_cache",
    ))


def playlist_id_from(arg):
    m = re.search(r"playlist[/:]([A-Za-z0-9]+)", arg)
    return m.group(1) if m else arg


def fetch_spotify_playlist(sp, playlist_id):
    meta = sp.playlist(playlist_id, fields="name,description")
    tracks = []
    page = sp.playlist_items(playlist_id, additional_types=["track"])
    while page:
        for entry in page["items"]:
            # Newer API responses call this "item"; older ones "track".
            t = entry.get("track") or entry.get("item")
            if not t or t.get("type") != "track" or t.get("is_local"):
                continue
            tracks.append({
                "id": t["id"],
                "title": t["name"],
                "artists": [a["name"] for a in t["artists"]],
                "album": (t.get("album") or {}).get("name", ""),
                "duration": round(t["duration_ms"] / 1000),
            })
        page = sp.next(page) if page.get("next") else None
    return meta["name"], meta.get("description") or "", tracks


# ---------------------------------------------------------------- matching

def normalize(s):
    s = s.lower()
    s = re.sub(r"\s*[\(\[]\s*(feat|ft|with)\.?[^\)\]]*[\)\]]", "", s)   # (feat. X)
    s = re.sub(r"\s+-\s+.*(remaster|version|mono|stereo|edit).*$", "", s)  # " - 2011 Remaster"
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def similarity(a, b):
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    if a in b or b in a:  # "song" vs "artist - song (official video)"
        return max(0.85, SequenceMatcher(None, a, b).ratio())
    return SequenceMatcher(None, a, b).ratio()


def duration_score(diff):
    if diff <= DURATION_GRACE:
        return 1.0
    return max(0.0, 1 - (diff - DURATION_GRACE) / (DURATION_FALLOFF - DURATION_GRACE))


def score_candidate(track, cand):
    """Return (score, duration_diff) for a YouTube candidate against a Spotify track."""
    yt_title = cand.get("title") or ""
    yt_artists = [a["name"] for a in (cand.get("artists") or []) if a.get("name")]
    yt_dur = cand.get("duration_seconds")
    if yt_dur is None:
        return -1.0, None

    diff = abs(yt_dur - track["duration"])
    title_sim = similarity(track["title"], yt_title)

    # Artist: best match against YouTube's artist list, or the artist name
    # appearing in the video title (common for uploaded music videos).
    artist_sim = 0.0
    for sa in track["artists"]:
        for ya in yt_artists:
            artist_sim = max(artist_sim, similarity(sa, ya))
        if normalize(sa) and normalize(sa) in normalize(yt_title):
            artist_sim = max(artist_sim, 0.9)

    penalty = 0.0
    sp_text = (track["title"] + " " + track["album"]).lower()
    yt_text = yt_title.lower()
    for word in UNWANTED:
        if re.search(rf"\b{word}\b", yt_text) and not re.search(rf"\b{word}\b", sp_text):
            penalty += 0.25

    score = 0.45 * duration_score(diff) + 0.35 * title_sim + 0.20 * artist_sim - penalty
    if cand.get("resultType") == "song":
        score += 0.05  # official audio is usually the cleanest match
    return score, diff


def find_best_match(yt, track):
    query = f"{track['title']} {' '.join(track['artists'][:2])}"
    candidates = []
    for flt in ("songs", "videos"):
        try:
            candidates += yt.search(query, filter=flt, limit=10)
        except Exception as e:  # network hiccup: retry once
            print(f"   search error ({e}), retrying...")
            time.sleep(2)
            try:
                candidates += yt.search(query, filter=flt, limit=10)
            except Exception:
                pass

    best = None
    for cand in candidates:
        if not cand.get("videoId"):
            continue
        score, diff = score_candidate(track, cand)
        if best is None or score > best["score"]:
            best = {
                "videoId": cand["videoId"],
                "yt_title": cand.get("title"),
                "yt_artists": ", ".join(a["name"] for a in (cand.get("artists") or []) if a.get("name")),
                "yt_duration": cand.get("duration_seconds"),
                "duration_diff": diff,
                "score": round(score, 3),
            }
    return best


# ---------------------------------------------------------------- youtube

def youtube_client():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if Path("yt_token.json").exists():
        creds = Credentials.from_authorized_user_file("yt_token.json", YT_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not Path("client_secret.json").exists():
                sys.exit("Missing client_secret.json (Google Cloud OAuth client, type 'Desktop app').")
            flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", YT_SCOPES)
            creds = flow.run_local_server(port=0)
        Path("yt_token.json").write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def is_quota_error(e):
    return "quotaExceeded" in str(e) or "dailyLimitExceeded" in str(e)


def add_to_playlist(yt, playlist_id, video_id, attempts=5):
    """Add one video, retrying the temporary errors YouTube returns (409/500/503).
    Returns False if it still fails; quota errors are raised so the run stops."""
    from googleapiclient.errors import HttpError

    delay = 3
    for attempt in range(attempts):
        try:
            yt.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": playlist_id,
                "resourceId": {"kind": "youtube#video", "videoId": video_id},
            }}).execute()
            return True
        except HttpError as e:
            if is_quota_error(e) or e.resp.status not in (409, 500, 503):
                if e.resp.status in (403, 404) and not is_quota_error(e):
                    return False  # video unavailable / not allowed in playlists
                raise
            if attempt < attempts - 1:
                time.sleep(delay)
                delay *= 2
    return False


# ---------------------------------------------------------------- state / report

def load_state(path):
    if path.exists():
        return json.loads(path.read_text())
    return {"youtube_playlist_id": None, "matches": {}, "added": []}


def save_state(path, state):
    path.write_text(json.dumps(state, indent=2))


def fmt(sec):
    return "" if sec is None else f"{sec // 60}:{sec % 60:02d}"


def write_report(path, tracks, matches):
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["#", "spotify_title", "spotify_artists", "spotify_len",
                    "youtube_title", "youtube_artists", "youtube_len",
                    "len_diff_s", "score", "flag", "youtube_url"])
        for i, t in enumerate(tracks, 1):
            m = matches.get(t["id"])
            if not m:
                w.writerow([i, t["title"], ", ".join(t["artists"]), fmt(t["duration"]),
                            "", "", "", "", "", "NO MATCH", ""])
                continue
            flag = "CHECK" if m["score"] < LOW_CONFIDENCE else ""
            w.writerow([i, t["title"], ", ".join(t["artists"]), fmt(t["duration"]),
                        m["yt_title"], m["yt_artists"], fmt(m["yt_duration"]),
                        m["duration_diff"], m["score"], flag,
                        f"https://www.youtube.com/watch?v={m['videoId']}"])


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("playlist", help="Spotify playlist URL, URI or ID")
    ap.add_argument("--name", help="YouTube playlist name (default: same as Spotify)")
    ap.add_argument("--privacy", default="private", choices=["private", "unlisted", "public"])
    ap.add_argument("--dry-run", action="store_true", help="Only find matches and write the CSV report")
    ap.add_argument("--min-score", type=float, default=0.0,
                    help="Skip adding tracks whose best match scores below this (e.g. 0.5)")
    args = ap.parse_args()

    from ytmusicapi import YTMusic

    pid = playlist_id_from(args.playlist)
    state_path = Path(f"transfer_{pid}.json")
    report_path = Path(f"matches_{pid}.csv")
    state = load_state(state_path)

    print("Reading Spotify playlist...")
    sp_name, sp_desc, tracks = fetch_spotify_playlist(spotify_client(), pid)
    print(f"'{sp_name}': {len(tracks)} tracks\n")

    # 1. Match (cached in the state file, so reruns don't search again)
    yt_search = YTMusic()
    for i, t in enumerate(tracks, 1):
        if t["id"] in state["matches"]:
            continue
        label = f"{t['title']} - {', '.join(t['artists'])} [{fmt(t['duration'])}]"
        m = find_best_match(yt_search, t)
        if m:
            state["matches"][t["id"]] = m
            mark = "?" if m["score"] < LOW_CONFIDENCE else "✓"
            print(f"{mark} {i:>3}. {label}\n        -> {m['yt_title']} [{fmt(m['yt_duration'])}, "
                  f"Δ{m['duration_diff']}s, score {m['score']}]")
        else:
            print(f"✗ {i:>3}. {label}\n        -> no match found")
        save_state(state_path, state)

    write_report(report_path, tracks, state["matches"])
    flagged = sum(1 for t in tracks if state["matches"].get(t["id"], {"score": 0})["score"] < LOW_CONFIDENCE)
    print(f"\nMatch report: {report_path}  ({flagged} to double-check)")
    print(f"Tip: to fix a bad guess, edit its videoId in {state_path} before building.")

    if args.dry_run:
        return

    # 2. Build the YouTube playlist
    from googleapiclient.errors import HttpError

    yt = youtube_client()
    try:
        if not state["youtube_playlist_id"]:
            resp = yt.playlists().insert(part="snippet,status", body={
                "snippet": {"title": args.name or sp_name,
                            "description": (sp_desc + "\n\nCopied from Spotify.").strip()},
                "status": {"privacyStatus": args.privacy},
            }).execute()
            state["youtube_playlist_id"] = resp["id"]
            save_state(state_path, state)
            print(f"\nCreated YouTube playlist '{args.name or sp_name}'")
            time.sleep(5)  # a brand-new playlist often rejects inserts for a few seconds

        added = set(state["added"])
        failed = []
        for i, t in enumerate(tracks, 1):
            m = state["matches"].get(t["id"])
            if t["id"] in added or not m or m["score"] < args.min_score:
                continue
            ok = add_to_playlist(yt, state["youtube_playlist_id"], m["videoId"])
            if ok:
                added.add(t["id"])
                state["added"] = sorted(added)
                save_state(state_path, state)
                print(f"+ {i:>3}. {t['title']}")
            else:
                failed.append(t)
                print(f"! {i:>3}. {t['title']}: YouTube kept refusing this video, skipped")
            time.sleep(0.5)
        if failed:
            print(f"\n{len(failed)} song(s) were skipped. Rerun the same command to retry them, "
                  f"or change their videoId in {state_path}.")
    except HttpError as e:
        if is_quota_error(e):
            print("\nYouTube API daily quota reached. Progress is saved: "
                  "run the same command again tomorrow to continue.")
        else:
            raise

    total = sum(1 for t in tracks if t["id"] in state["matches"])
    print(f"\n{len(state['added'])}/{total} matched tracks added: "
          f"https://www.youtube.com/playlist?list={state['youtube_playlist_id']}")


if __name__ == "__main__":
    main()
