#!/usr/bin/env python3
"""Molly Musix download server.

The app sends a YouTube link, this server runs yt-dlp, and the app pulls the
finished audio files back and stores them on the phone. Python standard
library only, so the only outside tools are yt-dlp (and node for its YouTube
challenge solver).

Environment:
  ACCESS_TOKEN   required. The app must send it. Pick something long.
  PORT           default 8080
  ALLOWED_ORIGIN default *  (set to your site, e.g. https://you.github.io)
  MAX_ITEMS      default 200  songs per playlist
  JOB_TTL        default 1800 seconds to keep finished files
  YTDLP          default yt-dlp
  YTDLP_ARGS     extra yt-dlp flags, e.g. "--cookies /data/cookies.txt"
"""
import hmac
import html as htmllib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

TOKEN = os.environ.get("ACCESS_TOKEN", "")
PORT = int(os.environ.get("PORT", "8080"))
ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
WORK = Path(os.environ.get("WORK_DIR", "/tmp/molly-jobs"))
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "200"))
TTL = int(os.environ.get("JOB_TTL", "1800"))
YTDLP = os.environ.get("YTDLP", "yt-dlp")
EXTRA = shlex.split(os.environ.get("YTDLP_ARGS", ""))

# Optional YouTube login: paste the contents of a cookies.txt into the COOKIES_TXT env var.
_ck = os.environ.get("COOKIES_TXT", "").strip()
if _ck:
    if "\\n" in _ck and "\n" not in _ck:  # newlines pasted as literal \n
        _ck = _ck.replace("\\n", "\n").replace("\\t", "\t")
    _p = Path("/tmp/molly_cookies.txt")
    _p.write_text(_ck + "\n", encoding="utf-8")
    _p.chmod(0o600)
    EXTRA += ["--cookies", str(_p)]

JOBS = {}
LOCK = threading.Lock()
SLOTS = threading.Semaphore(2)  # at most two jobs download at once

MIME = {"m4a": "audio/mp4", "mp4": "audio/mp4", "webm": "audio/webm",
        "opus": "audio/ogg", "ogg": "audio/ogg", "mp3": "audio/mpeg"}


def yt_flags():
    """Newer yt-dlp needs a JS runtime for YouTube. Use node when it is supported."""
    try:
        h = subprocess.run([YTDLP, "--help"], capture_output=True, text=True, timeout=60).stdout
        if "--js-runtimes" in h and shutil.which("node"):
            return ["--js-runtimes", "node"]
    except Exception:
        pass
    return []


FLAGS = []


def canonical(url, mode):
    """Turn whatever was pasted into a clean YouTube URL, or None."""
    try:
        u = urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https"):
        return None
    if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
        return None
    q = parse_qs(u.query)
    lid = (q.get("list") or [None])[0]
    vid = (q.get("v") or [None])[0]
    if host == "youtu.be":
        vid = u.path.lstrip("/") or None
    if lid and not re.fullmatch(r"[\w-]+", lid):
        lid = None
    if vid and not re.fullmatch(r"[\w-]{6,20}", vid):
        vid = None
    if not lid and not vid:
        return None
    use_list = bool(lid) if mode == "album" else not vid
    if use_list and lid:
        mix = None
        if lid.startswith("RD"):
            mix = vid or (lid[2:] if len(lid) == 13 else None)
        if mix:
            return f"https://www.youtube.com/watch?v={mix}&list={lid}"
        return f"https://www.youtube.com/playlist?list={lid}"
    if vid:
        return f"https://www.youtube.com/watch?v={vid}"
    return None


UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")
PAGE_HOSTS = ("open.spotify.com", "music.apple.com", "embed.music.apple.com")
SPOTIFY_PATH = re.compile(r"^/(?:intl-[a-zA-Z-]+/)?(playlist|album|track)/([A-Za-z0-9]{10,30})/?$")


def classify(url, mode):
    """What was pasted? Returns a spec dict for YouTube, Spotify or Apple Music, or None."""
    try:
        u = urlparse(url.strip())
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https"):
        return None
    if host == "open.spotify.com":
        m = SPOTIFY_PATH.match(u.path)
        return {"kind": "spotify", "type": m.group(1), "id": m.group(2)} if m else None
    if host == "music.apple.com":
        parts = [p for p in u.path.split("/") if p]
        if (len(parts) >= 3 and re.fullmatch(r"[a-z]{2}", parts[0]) and parts[1] in ("album", "playlist", "song")
                and all(re.fullmatch(r"[^\s/?#]+", p) for p in parts[:4])):
            i = (parse_qs(u.query).get("i") or [None])[0]
            if i and not re.fullmatch(r"\d{4,20}", i):
                i = None
            return {"kind": "apple", "url": "https://music.apple.com/" + "/".join(parts[:4]), "song": i,
                    "single": parts[1] == "song" or bool(i)}
        return None
    src = canonical(url, mode)
    return {"kind": "yt", "src": src} if src else None


class _SameSiteOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlparse(newurl)
        if p.scheme != "https" or (p.hostname or "").lower() not in PAGE_HOSTS:
            raise RuntimeError("Unexpected redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_page(url, limit=6_000_000):
    """Fetch a public Spotify / Apple Music page. Only those hosts, https only."""
    p = urlparse(url)
    if p.scheme != "https" or (p.hostname or "").lower() not in PAGE_HOSTS:
        raise RuntimeError("Unsupported link")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    opener = urllib.request.build_opener(_SameSiteOnly)
    with opener.open(req, timeout=25) as r:
        return r.read(limit).decode("utf-8", "replace")


def walk(o):
    """Yield every dict inside a nested JSON value."""
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


def tidy(s):
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def spotify_tracks(kind, sid):
    page = fetch_page(f"https://open.spotify.com/embed/{kind}/{sid}")
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise RuntimeError("Couldn't read that Spotify link. Is it public?")
    data = json.loads(m.group(1))
    ent = next((d for d in walk(data) if isinstance(d.get("trackList"), list)), None)
    out, title = [], ""
    if ent:
        title = tidy(ent.get("name") or ent.get("title"))
        for t in ent["trackList"]:
            if not isinstance(t, dict):
                continue
            name = tidy(t.get("title") or t.get("name"))
            artist = tidy(t.get("subtitle")) or ", ".join(
                tidy(a.get("name")) for a in (t.get("artists") or []) if isinstance(a, dict))
            if name:
                out.append({"title": name, "artist": artist, "dur": (t.get("duration") or 0) / 1000 or None})
    else:
        ent = next((d for d in walk(data) if d.get("type") == "track" and (d.get("name") or d.get("title"))), None) \
            or next((d for d in walk(data) if d.get("name") and isinstance(d.get("artists"), list)), None)
        if ent:
            name = tidy(ent.get("name") or ent.get("title"))
            artist = ", ".join(tidy(a.get("name")) for a in (ent.get("artists") or []) if isinstance(a, dict)) \
                or tidy(ent.get("subtitle"))
            out.append({"title": name, "artist": artist, "dur": (ent.get("duration") or 0) / 1000 or None})
            title = name
    return title, out


def iso_dur(s):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", s or "")
    if not m or not any(m.groups()):
        return None
    h, mi, se = (float(x) if x else 0 for x in m.groups())
    return h * 3600 + mi * 60 + se


def ld_artist(o):
    a = o.get("byArtist") or o.get("author") or o.get("creator")
    if isinstance(a, list):
        return ", ".join(tidy(x.get("name") if isinstance(x, dict) else str(x)) for x in a)
    if isinstance(a, dict):
        return tidy(a.get("name"))
    return tidy(a) if isinstance(a, str) else ""


def apple_tracks(spec):
    page = fetch_page(spec["url"])
    title, out = "", []
    for b in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            d = json.loads(b)
        except ValueError:
            continue
        for o in (d if isinstance(d, list) else [d]):
            if not isinstance(o, dict):
                continue
            typ = o.get("@type")
            typ = typ[0] if isinstance(typ, list) and typ else typ
            if typ in ("MusicAlbum", "MusicPlaylist"):
                title = title or tidy(o.get("name"))
                fallback = ld_artist(o)
                for t in o.get("track") or []:
                    if isinstance(t, dict) and t.get("name"):
                        out.append({"title": tidy(t["name"]), "artist": ld_artist(t) or fallback,
                                    "dur": iso_dur(t.get("duration")), "url": t.get("url") or ""})
            elif typ == "MusicRecording" and o.get("name"):
                title = title or tidy(o["name"])
                out.append({"title": tidy(o["name"]), "artist": ld_artist(o),
                            "dur": iso_dur(o.get("duration")), "url": o.get("url") or ""})
    if not out:  # fallback: the page's embedded app data
        m = re.search(r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', page, re.S)
        if m:
            try:
                seen = set()
                for d in walk(json.loads(m.group(1))):
                    if isinstance(d.get("title"), str) and isinstance(d.get("artistName"), str):
                        key = (d["title"], d["artistName"])
                        if key not in seen:
                            seen.add(key)
                            dur = d.get("duration")
                            out.append({"title": tidy(d["title"]), "artist": tidy(d["artistName"]),
                                        "dur": dur / 1000 if isinstance(dur, (int, float)) and dur > 1000 else None,
                                        "url": ""})
            except ValueError:
                pass
        if not title:
            t = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', page)
            title = tidy(htmllib.unescape(t.group(1))) if t else ""
            title = re.sub(r"\s+(on|by)\s+Apple\s*Music.*$", "", title, flags=re.I)
    if spec.get("song"):
        out = [t for t in out if "i=" + spec["song"] in t.get("url", "")] or out[:0]
        if not out:
            raise RuntimeError("Couldn't find that song on the Apple Music page")
    return title, out


def clean_artist(a):
    return re.sub(r"\s*-\s*Topic$", "", a or "").strip()


def list_youtube(job):
    r = subprocess.run(
        [YTDLP, "--no-warnings", "--flat-playlist", "--playlist-end", str(MAX_ITEMS),
         "-J", *FLAGS, *EXTRA, "--", job["spec"]["src"]],
        capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(last_line(r.stderr) or "Couldn't read that link")
    meta = json.loads(r.stdout)
    entries = [e for e in (meta.get("entries") or [meta]) if e and e.get("id")]
    if not entries:
        raise RuntimeError("Nothing to download there")
    return meta.get("title") or "", [
        {"id": e["id"], "title": e.get("title") or e["id"],
         "artist": clean_artist(e.get("artist") or e.get("uploader") or e.get("channel"))} for e in entries]


def list_external(job):
    spec = job["spec"]
    try:
        title, tracks = spotify_tracks(spec["type"], spec["id"]) if spec["kind"] == "spotify" else apple_tracks(spec)
    except RuntimeError:
        raise
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("Couldn't read that link. Make sure the playlist or album is public.") from e
    if not tracks:
        raise RuntimeError("No songs found in that link. Make sure it's public.")
    return title, tracks[:MAX_ITEMS]


def fetch_item(job, it):
    """Download one song. Returns (filename, error)."""
    out = job["dir"] / f"{it['i']:03d}.%(ext)s"
    base = [YTDLP, "--no-warnings", "-f", "bestaudio[ext=m4a]/bestaudio", "--no-mtime",
            "-o", str(out), *FLAGS, *EXTRA]
    if it.get("id"):
        attempts = [["--no-playlist", "--", "https://www.youtube.com/watch?v=" + it["id"]]]
    else:
        q = f"{it['artist']} - {it['title']}".strip(" -") + " audio"
        dur = it.get("dur")
        if dur:  # strict length match first, then looser: avoids live cuts, remixes and long mixes
            tol = (max(8, dur * .04), max(25, dur * .25))
            attempts = [["--max-downloads", "1", "--match-filter",
                         f"duration>={max(1, dur - t):.0f} & duration<={dur + t:.0f}", "--", f"ytsearch8:{q}"]
                        for t in tol]
        else:
            attempts = [["--max-downloads", "1", "--match-filter", "duration<=900", "--", f"ytsearch8:{q}"]]
    err = ""
    for extra in attempts:
        r = subprocess.run(base + extra, capture_output=True, text=True, timeout=600)
        files = [p for p in job["dir"].glob(f"{it['i']:03d}.*") if p.suffix not in (".part", ".ytdl", ".temp")]
        if files and r.returncode in (0, 101):
            return files[0], ""
        err = last_line(r.stderr) or "No match found"
    return None, err


def run_job(job):
    with SLOTS:
        try:
            job["state"] = "listing"
            title, entries = list_youtube(job) if job["spec"]["kind"] == "yt" else list_external(job)
            job["title"] = title
            job["items"] = [{"i": n, "state": "queued", **e} for n, e in enumerate(entries, 1)]
            job["state"] = "downloading"
            for it in job["items"]:
                it["state"] = "working"
                f, err = fetch_item(job, it)
                if f:
                    it["file"] = f.name
                    it["mime"] = MIME.get(f.suffix.lstrip("."), "application/octet-stream")
                    it["state"] = "done"
                else:
                    it["state"] = "error"
                    it["error"] = err or "failed"
                    print(f"[fail] {it['title']!r}: {it['error']}", flush=True)
            job["state"] = "done"
        except Exception as e:  # noqa: BLE001
            job["state"] = "error"
            job["error"] = str(e)[:300]
        finally:
            job["finished"] = time.time()


def last_line(s):
    lines = [l.strip() for l in (s or "").strip().splitlines() if l.strip()]
    return lines[-1][:300] if lines else ""


def public(job):
    return {"id": job["id"], "state": job["state"], "title": job.get("title", ""),
            "error": job.get("error"),
            "items": [{k: v for k, v in it.items() if k in ("i", "title", "artist", "state", "error", "mime")}
                      for it in job.get("items", [])]}


def cleaner():
    while True:
        time.sleep(300)
        now = time.time()
        with LOCK:
            old = [k for k, j in JOBS.items()
                   if (j.get("finished") and now - j["finished"] > TTL) or now - j["created"] > TTL * 6]
            for k in old:
                shutil.rmtree(JOBS[k]["dir"], ignore_errors=True)
                del JOBS[k]


class H(BaseHTTPRequestHandler):
    server_version = "MollyMusix/1"

    def log_message(self, *a):
        pass

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", ORIGIN)
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def send_json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def authed(self):
        got = self.headers.get("Authorization", "")
        if got.startswith("Bearer "):
            got = got[7:]
        return hmac.compare_digest(got.encode(), TOKEN.encode())

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            return self.send_json(200, {"ok": True, "authed": self.authed()})
        if not self.authed():
            return self.send_json(401, {"error": "Wrong access code"})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{32})", path)
        if m:
            job = JOBS.get(m.group(1))
            return self.send_json(200, public(job)) if job else self.send_json(404, {"error": "Job expired"})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]{32})/files/(\d+)", path)
        if m:
            job = JOBS.get(m.group(1))
            it = next((x for x in (job or {}).get("items", []) if x["i"] == int(m.group(2))), None)
            if not it or it.get("state") != "done":
                return self.send_json(404, {"error": "Not ready"})
            p = job["dir"] / it["file"]
            self.send_response(200)
            self.cors()
            self.send_header("Content-Type", it["mime"])
            self.send_header("Content-Length", str(p.stat().st_size))
            self.end_headers()
            with open(p, "rb") as f:
                shutil.copyfileobj(f, self.wfile)
            return
        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        if urlparse(self.path).path != "/api/jobs":
            return self.send_json(404, {"error": "Not found"})
        if not self.authed():
            return self.send_json(401, {"error": "Wrong access code"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 10_000:
                raise ValueError
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send_json(400, {"error": "Bad request"})
        mode = "single" if body.get("mode") == "single" else "album"
        spec = classify(str(body.get("url", "")), mode)
        if not spec:
            return self.send_json(400, {"error": "That doesn't look like a YouTube, Spotify or Apple Music link"})
        jid = uuid.uuid4().hex
        job = {"id": jid, "spec": spec, "state": "queued", "created": time.time(), "dir": WORK / jid, "items": []}
        job["dir"].mkdir(parents=True, exist_ok=True)
        with LOCK:
            JOBS[jid] = job
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
        self.send_json(200, {"id": jid})


def main():
    global FLAGS
    if len(TOKEN) < 8:
        raise SystemExit("Set ACCESS_TOKEN to something at least 8 characters long.")
    WORK.mkdir(parents=True, exist_ok=True)
    FLAGS = yt_flags()
    threading.Thread(target=cleaner, daemon=True).start()
    print(f"Molly Musix server on :{PORT}  (yt-dlp flags: {FLAGS or 'none'})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()


if __name__ == "__main__":
    main()
