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
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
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


def clean_artist(a):
    return re.sub(r"\s*-\s*Topic$", "", a or "").strip()


def run_job(job):
    with SLOTS:
        try:
            job["state"] = "listing"
            r = subprocess.run(
                [YTDLP, "--no-warnings", "--flat-playlist", "--playlist-end", str(MAX_ITEMS),
                 "-J", *FLAGS, *EXTRA, "--", job["src"]],
                capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                raise RuntimeError(last_line(r.stderr) or "Couldn't read that link")
            meta = json.loads(r.stdout)
            entries = [e for e in (meta.get("entries") or [meta]) if e and e.get("id")]
            if not entries:
                raise RuntimeError("Nothing to download there")
            job["title"] = meta.get("title") or ""
            job["items"] = [{
                "i": n, "id": e["id"], "title": e.get("title") or e["id"],
                "artist": clean_artist(e.get("artist") or e.get("uploader") or e.get("channel")),
                "state": "queued"} for n, e in enumerate(entries, 1)]
            job["state"] = "downloading"
            for it in job["items"]:
                it["state"] = "working"
                out = job["dir"] / f"{it['i']:03d}.%(ext)s"
                r = subprocess.run(
                    [YTDLP, "--no-warnings", "--no-playlist", "-f", "bestaudio[ext=m4a]/bestaudio",
                     "--no-mtime", "-o", str(out), *FLAGS, *EXTRA, "--",
                     "https://www.youtube.com/watch?v=" + it["id"]],
                    capture_output=True, text=True, timeout=600)
                files = [p for p in job["dir"].glob(f"{it['i']:03d}.*")
                         if p.suffix not in (".part", ".ytdl", ".temp")]
                if r.returncode == 0 and files:
                    it["file"] = files[0].name
                    it["mime"] = MIME.get(files[0].suffix.lstrip("."), "application/octet-stream")
                    it["state"] = "done"
                else:
                    it["state"] = "error"
                    it["error"] = last_line(r.stderr) or "failed"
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
        src = canonical(str(body.get("url", "")), mode)
        if not src:
            return self.send_json(400, {"error": "That doesn't look like a YouTube link"})
        jid = uuid.uuid4().hex
        job = {"id": jid, "src": src, "state": "queued", "created": time.time(), "dir": WORK / jid, "items": []}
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
