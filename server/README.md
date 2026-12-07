# Molly Musix download server

The app can't download from YouTube on its own (browsers block it), so this small
server does it. You paste a link in the app, the server runs yt-dlp, and the app
pulls the songs back and saves them on your phone. No Termux or a-Shell needed.

## Deploy on Render (free, about 5 minutes)

1. Push this repo to GitHub (it already is).
2. On render.com: **New → Blueprint**, pick this repo. It reads `render.yaml`.
3. When it's live, open the service → **Environment** and copy `ACCESS_TOKEN`
   (Render generated it).
4. In the app: Load Music → **Server settings**. Paste the service URL
   (`https://….onrender.com`) and the access code, then **Test connection**.

The free plan sleeps after 15 minutes idle, so the first download after a break
takes about a minute to wake up.

## Important: YouTube blocks many cloud servers

YouTube often refuses requests from data-centre IP addresses, and Render is one.
If downloads fail with "Sign in to confirm you're not a bot":

- **Best fix:** run the server at home (a PC or Raspberry Pi that stays on) and
  expose it with a free Cloudflare Tunnel so it has an https address. Home
  internet IPs are rarely blocked.
- **Or** give yt-dlp your YouTube cookies: export them to a `cookies.txt`, put the
  file on the server and set `YTDLP_ARGS=--cookies /path/cookies.txt`.
  Use a throwaway account; heavy automated use can get an account flagged.

## Run it anywhere

```
pip install -U yt-dlp
ACCESS_TOKEN=pick-something-long python3 server.py
```

Needs Python 3.9+. Install Node.js too, because recent yt-dlp uses it to solve
YouTube's challenges (the server turns that on automatically).

Settings (environment variables): `ACCESS_TOKEN` (required), `PORT`,
`ALLOWED_ORIGIN` (set to your site's address to lock it down), `MAX_ITEMS`,
`JOB_TTL`, `YTDLP_ARGS`.

## Notes

- The app must be on https, so the server must be https too (Render and
  Cloudflare Tunnel both are).
- Keep the access code private. Anyone with it can use your server.
- Downloading from YouTube is against their terms of service. Use it for your own
  personal listening.

## Spotify and Apple Music links

Paste a public Spotify or Apple Music playlist, album or song link into the app and press **Download & Add**.
The server reads the public track list (no login, no DRM bypass), finds each song on YouTube by artist, title
and length, and saves the audio. Notes:

- Matches can occasionally be a different version (live, remix). Songs with no match are skipped and counted.
- Spotify's public page lists roughly the first 100 tracks of a playlist.
- Only open.spotify.com and music.apple.com links are accepted; private playlists won't work.
- These page formats are not an official API and may change.

## Fixing "Sign in to confirm you're not a bot" (COOKIES_TXT)

1. On a computer, open a private/incognito window, log into YouTube with a spare Google account, then open
   `youtube.com/robots.txt` in that same tab and export cookies with a "Get cookies.txt LOCALLY" extension. Close the window.
2. In Render: your service, Environment, add `COOKIES_TXT` and paste the whole file contents as the value.
3. Save. The server redeploys and uses the login. Cookies expire; repeat if the error comes back.
