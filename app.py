# Privates BitChord-Addon: SoundCloud + optional YT Music + Download über yt-dlp
import json, os, re, shutil, subprocess, tempfile, threading, time, unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

API = "https://api-v2.soundcloud.com"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/140.0"}

KEY = os.environ.get("ADDON_KEY", "")
BASE = os.environ.get("RENDER_EXTERNAL_URL", "")
YTDLP = os.environ.get("YTDLP_BIN", "yt-dlp")
DL_DIR = os.environ.get("DOWNLOAD_DIR", os.path.join(tempfile.gettempdir(), "bitchord_dl"))
USE_YTM = os.environ.get("INCLUDE_YTM", "1").lower() not in ("0", "false", "no")

client_id = None
ytm = None
CACHE = tempfile.mkdtemp()
links = {}  # track_id -> (expires, url)

hls_lock = threading.Lock()
dl_lock = threading.Lock()


def get_text(url):
    with urlopen(Request(url, headers=UA), timeout=15) as r:
        return r.read().decode("utf-8", "replace")


def grab_client_id():
    html = get_text("https://soundcloud.com/")
    for src in reversed(re.findall(r'src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"', html)):
        m = re.search(r'client_id\s*[:=]\s*"([A-Za-z0-9]{32})"', get_text(src))
        if m:
            return m.group(1)
    raise RuntimeError("keine client_id gefunden")


def sc_get(path, **params):
    global client_id
    for _ in range(2):
        if not client_id:
            client_id = grab_client_id()
        sep = "&" if "?" in path else "?"
        q = urlencode({**params, "client_id": client_id})
        try:
            return json.loads(get_text(path + sep + q))
        except HTTPError as e:
            if e.code not in (401, 403):
                raise
            client_id = None
    raise RuntimeError("soundcloud blockt")


def find_ffmpeg():
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def is_full_stream(t):
    if t.get("policy") in ("SNIP", "BLOCK"):
        return False
    trans = (t.get("media") or {}).get("transcodings") or []
    return any(not x.get("snipped") and x["format"]["protocol"] in ("progressive", "hls") for x in trans)


def is_free_dl(t):
    return bool(t.get("downloadable") and t.get("has_downloads_left", True))


def meta_line(t):
    date = (t.get("release_date") or t.get("display_date") or t.get("created_at") or "")[:10]
    out = ["SoundCloud"]
    if date:
        out.append(".".join(reversed(date.split("-"))))
    for k, label in (("playback_count", "Plays"), ("likes_count", "Likes"), ("comment_count", "Kommentare")):
        if t.get(k) is not None:
            out.append(f"{t[k]:,} {label}".replace(",", "."))
    return " · ".join(out)


def sc_track(t, dl=False):
    tid = str(t["id"])
    art = t.get("artwork_url")
    prefix = f"{BASE}/{KEY}/dl" if dl else f"{BASE}/{KEY}"
    return {
        "id": tid,
        "title": t["title"],
        "artist": (t.get("publisher_metadata") or {}).get("artist") or (t.get("user") or {}).get("username", "Unbekannt"),
        "album": meta_line(t),
        "duration": round(t["duration"] / 1000),
        "artworkURL": art.replace("-large", "-t500x500") if art else None,
        "format": "mp3",
        "audioQuality": "HIGH",
        "source": "soundcloud",
        "downloadUrl": f"{prefix}/download/{tid}" if BASE and KEY else None,
    }


def parse_len(v):
    if isinstance(v, (int, float)):
        return int(v)
    if not isinstance(v, str):
        return 0
    sec = 0
    for part in v.split(":"):
        if part.isdigit():
            sec = sec * 60 + int(part)
    return sec


def ytm_search(q, dl=False, limit=15):
    global ytm
    if not USE_YTM or not q:
        return []
    try:
        if ytm is None:
            from ytmusicapi import YTMusic
            ytm = YTMusic()
    except Exception as e:
        print("ytmusicapi fehlt/kaputt:", e, flush=True)
        return []

    prefix = f"{BASE}/{KEY}/dl" if dl else f"{BASE}/{KEY}"
    seen, tracks = set(), []
    for flt in ("songs", "videos"):
        try:
            rows = ytm.search(q, filter=flt, limit=limit)
        except Exception as e:
            print("ytm search error:", e, flush=True)
            continue
        for r in rows:
            vid = r.get("videoId")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            thumbs = r.get("thumbnails") or []
            artists = ", ".join(a["name"] for a in (r.get("artists") or []) if a.get("name")) or "Unbekannt"
            album = (r.get("album") or {}).get("name") or "YT Music"
            tid = f"yt_{vid}"
            tracks.append({
                "id": tid,
                "title": r.get("title") or vid,
                "artist": artists,
                "album": f"YT Music · {album}",
                "duration": parse_len(r.get("length") or r.get("duration")),
                "artworkURL": thumbs[-1].get("url") if thumbs else None,
                "format": "mp3",
                "audioQuality": "HIGH",
                "source": "ytmusic",
                "downloadUrl": f"{prefix}/download/{tid}" if BASE and KEY else None,
            })
            if len(tracks) >= limit:
                return tracks
    return tracks


def source_url(tid):
    if tid.startswith("yt_"):
        return f"https://music.youtube.com/watch?v={tid[3:]}"
    try:
        t = sc_get(f"{API}/tracks/{tid}")
        if t.get("permalink_url"):
            return t["permalink_url"]
    except Exception:
        pass
    return f"https://soundcloud.com/tracks/{tid}"


def run_ytdlp_mp3(tid):
    os.makedirs(DL_DIR, exist_ok=True)
    raw_id = tid[3:] if tid.startswith("yt_") else tid
    marker = f"[{raw_id}].mp3"

    with dl_lock:
        for name in os.listdir(DL_DIR):
            if name.endswith(".mp3") and marker in name:
                return os.path.join(DL_DIR, name)

        out = os.path.join(DL_DIR, "%(title)s [%(id)s].%(ext)s")
        cmd = [YTDLP, "--no-playlist", "--no-progress", "-x", "--audio-format", "mp3", "--audio-quality", "0", "-o", out]
        ff = find_ffmpeg()
        if ff:
            cmd += ["--ffmpeg-location", ff]
        cmd.append(source_url(tid))
        subprocess.run(cmd, check=True, timeout=300)

        for name in os.listdir(DL_DIR):
            if name.endswith(".mp3") and marker in name:
                return os.path.join(DL_DIR, name)
        raise RuntimeError("mp3 nach yt-dlp nicht gefunden")


def get_stream(tid, only_free=False):
    if tid.startswith("yt_"):
        if only_free:
            return None
        cmd = [YTDLP, "--no-playlist", "-f", "bestaudio[ext=m4a]/bestaudio/best", "-g", source_url(tid)]
        lines = subprocess.check_output(cmd, text=True, timeout=60).strip().splitlines()
        if not lines:
            return None
        url = lines[0]
        codec = "aac" if ("m4a" in url or "mp4" in url) else "mp3"
        return {"url": url, "format": codec, "codec": codec, "quality": "HIGH", "manifest": "none"}

    t = sc_get(f"{API}/tracks/{tid}")
    if t.get("policy") in ("SNIP", "BLOCK"):
        return None
    opts = [x for x in (t.get("media") or {}).get("transcodings", [])
            if not x.get("snipped") and x["format"]["protocol"] in ("progressive", "hls")]
    if only_free and not is_free_dl(t):
        opts = []
    if not opts:
        return None

    pick = next((x for x in opts if x["format"]["protocol"] == "progressive"), opts[0])
    link = sc_get(pick["url"], track_authorization=t.get("track_authorization", ""))["url"]
    mime = pick["format"].get("mime_type", "")
    codec = "mp3" if "mpeg" in mime else "opus" if "opus" in mime else "aac"
    hls = pick["format"]["protocol"] == "hls"
    if (hls and codec == "aac") or not hls:
        links[tid] = (time.time() + 300, link)
        link = f"{BASE}/{KEY}/audio/{tid}"
    return {"url": link, "format": codec, "codec": codec, "quality": "HIGH",
            "manifest": "hls" if "/audio/" not in link else "none"}


def make_m4a(tid, playlist):
    path = os.path.join(CACHE, tid + ".m4a")
    with hls_lock:
        if os.path.exists(path):
            return path
        ff = find_ffmpeg()
        if not ff:
            raise RuntimeError("ffmpeg fehlt")
        tmp = path + ".part"
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", playlist, "-vn", "-c", "copy",
                        "-movflags", "+faststart", "-f", "mp4", tmp], check=True, timeout=60)
        os.replace(tmp, path)
        files = sorted((os.path.join(CACHE, f) for f in os.listdir(CACHE)), key=os.path.getmtime)
        for old in files[:-3]:
            os.remove(old)
    return path


def valid_id(tid):
    return tid.isdigit() or bool(re.fullmatch(r"yt_[A-Za-z0-9_-]{6,20}", tid))


def handle_json(path):
    u = urlsplit(path)
    if u.path == "/health":
        return 200, {"ok": True}
    parts = u.path.strip("/").split("/")
    if not KEY or not parts or parts[0] != KEY:
        return 404, {"error": "not found"}

    rest = parts[1:]
    dl = rest[:1] == ["dl"]
    if dl:
        rest = rest[1:]

    if rest == ["manifest.json"]:
        return 200, {
            "id": "local.soundcloud.free" if dl else "local.soundcloud.ytm.addon",
            "name": "SoundCloud Downloads" if dl else "SoundCloud + YT Music",
            "version": "1.2.0",
            "resources": ["search", "stream", "download"],
            "types": ["track"],
            "contentType": "music",
            "allowDownloads": 1,
        }

    if rest == ["search"]:
        q = parse_qs(u.query).get("q", [""])[0].strip()
        sc_list = []
        if q:
            raw = sc_get(f"{API}/search/tracks", q=q, limit=25).get("collection") or []
            sc_list = [sc_track(t, dl=dl) for t in raw if is_full_stream(t) and (not dl or is_free_dl(t))]
        yt_list = [] if dl else ytm_search(q, dl=dl, limit=15)

        # grob abwechselnd mischen, damit beide Quellen oben auftauchen
        mixed = []
        for i in range(max(len(sc_list), len(yt_list))):
            if i < len(sc_list):
                mixed.append(sc_list[i])
            if i < len(yt_list):
                mixed.append(yt_list[i])
        return 200, {"tracks": mixed, "albums": [], "artists": [], "playlists": []}

    if len(rest) == 2 and rest[0] == "stream" and valid_id(rest[1]):
        res = get_stream(rest[1], only_free=dl)
        return (200, res) if res else (404, {"error": "kein Stream"})

    return 404, {"error": "not found"}


class Handler(BaseHTTPRequestHandler):
    def send_download(self, tid):
        path = run_ytdlp_mp3(tid)
        name = os.path.basename(path)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename*=UTF-8\'\'{quote(name)}')
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            with open(path, "rb") as f:
                try:
                    shutil.copyfileobj(f, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    def send_audio(self, tid):
        if links.get(tid, (0, ""))[0] < time.time():
            get_stream(tid)
        target = links[tid][1]
        if ".m3u8" in target:
            return self.send_range_file(make_m4a(tid, target), "audio/mp4")

        hdrs = dict(UA)
        if self.headers.get("Range"):
            hdrs["Range"] = self.headers["Range"]
        try:
            upstream = urlopen(Request(target, headers=hdrs, method=self.command), timeout=20)
        except HTTPError as e:
            upstream = e
            links.pop(tid, None)

        with upstream:
            code = upstream.status if hasattr(upstream, "status") else upstream.code
            self.send_response(code)
            for h in ("Content-Type", "Content-Length", "Content-Range"):
                if upstream.headers.get(h):
                    self.send_header(h, upstream.headers[h])
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if self.command == "GET":
                try:
                    shutil.copyfileobj(upstream, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    def send_range_file(self, path, mime):
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            start, end, status = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and any(m.groups()):
                a, b = m.groups()
                start = int(a) if a else max(size - int(b), 0)
                end = min(int(b), size - 1) if (a and b) else size - 1
                status = 206
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "GET":
                f.seek(start)
                left = end - start + 1
                try:
                    while left:
                        chunk = f.read(min(left, 65536))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        self.do_GET()

    def do_GET(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        if KEY and len(parts) == 3 and parts[:2] == [KEY, "audio"] and valid_id(parts[2]):
            try:
                self.send_audio(parts[2])
            except Exception as e:
                print("audio err:", e, flush=True)
                self.send_error(502)
            return

        if KEY and len(parts) == 3 and parts[:2] == [KEY, "download"] and valid_id(parts[2]):
            try:
                self.send_download(parts[2])
            except Exception as e:
                print("dl err:", e, flush=True)
                self.send_error(502)
            return

        if KEY and len(parts) == 4 and parts[:3] == [KEY, "dl", "download"] and valid_id(parts[3]):
            try:
                self.send_download(parts[3])
            except Exception as e:
                print("dl err:", e, flush=True)
                self.send_error(502)
            return

        try:
            code, payload = handle_json(self.path)
        except Exception as e:
            print("route err:", e, flush=True)
            code, payload = 502, {"error": str(e)}

        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
