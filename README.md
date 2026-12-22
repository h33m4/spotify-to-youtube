# Spotify to YouTube playlist

Copies a Spotify playlist to a new YouTube playlist. For each track it searches
YouTube Music and picks the result whose length is closest to the Spotify
track, also weighing how well the title and artist match. Live versions,
remixes, covers, sped-up edits and the like score lower unless the Spotify
title has the same word.

## Setup

1. **Spotify:** create an app at <https://developer.spotify.com/dashboard> with
   the redirect URI `http://127.0.0.1:8888/callback`, then:
   ```bash
   export SPOTIPY_CLIENT_ID=your_id
   export SPOTIPY_CLIENT_SECRET=your_secret
   ```
2. **YouTube:** in Google Cloud Console, enable the **YouTube Data API v3**,
   create an OAuth client of type **Desktop app**, download it as
   `client_secret.json` into this folder, and add your Google account as a
   test user on the OAuth consent screen.
3. Install the packages:
   ```bash
   pip install -r requirements.txt
   ```

## Usage

Check the matches first. This writes `matches_<id>.csv`, with uncertain
matches marked `CHECK`:

```bash
python spotify_to_youtube.py "https://open.spotify.com/playlist/XXXX" --dry-run
```

Then build the playlist:

```bash
python spotify_to_youtube.py "https://open.spotify.com/playlist/XXXX" --privacy unlisted --name "My Playlist"
```

Quote the URL: zsh treats the `?` in it as a wildcard.

| Option | Meaning |
| --- | --- |
| `--dry-run` | Only find matches and write the CSV report |
| `--name` | YouTube playlist name (default: the Spotify name) |
| `--privacy` | `private` (default), `unlisted` or `public` |
| `--min-score` | Skip songs whose best match scores below this, e.g. `0.5` |

## Notes

- **Quota:** searching uses no YouTube API quota, but each song added costs 50
  of the default 10,000 daily units, so about 195 songs a day. Progress is
  saved in `transfer_<id>.json`; rerun the same command the next day to
  continue without duplicates.
- **Fixing a bad guess:** change that song's `videoId` in `transfer_<id>.json`
  before building.
- Local files and podcast episodes are skipped.
