"""SoundCloud- & YT-Music-Quelle für BitChord (inoffiziell, nur privat)."""
import json, os, re, shutil, subprocess, tempfile, threading, time, unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

API = "https://api-v2.soundcloud.com"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/140.0"}
KEY = os.environ.get("ADDON_KEY", "")
YTDLP = os.environ.get("YTDLP_BIN", "yt-dlp")
DL_DIR = os.environ.get("DOWNLOAD_DIR", os.path.join(tempfile.gettempdir(), "bitchord_dl"))
INCLUDE_YTM = os.environ.get("INCLUDE_YTM", "1") not in ("0", "false", "False")
client_id = None
BASE = os.environ.get("RENDER_EXTERNAL_URL", "")
lock = threading.Lock()
dl_lock = threading.Lock()
ytm_lock = threading.Lock()
_ytm = None
CACHE = tempfile.mkdtemp()
links = {}  # track_id -> (Ablaufzeit, Stream-Link)


def fetch(url):
    with urlopen(Request(url, headers=UA), timeout=15) as r:
        return r.read().decode("utf-8", "replace")


def find_client_id():
    """Öffentliche client_id aus den Skripten der SoundCloud-Webseite lesen."""
    html = fetch("https://soundcloud.com/")
    scripts = re.findall(r'src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"', html)
    for src in reversed(scripts):
        m = re.search(r'client_id\s*[:=]\s*"([A-Za-z0-9]{32})"', fetch(src))
        if m:
            return m.group(1)
    raise RuntimeError("client_id nicht gefunden")


def sc(url, **params):
    """API-Aufruf; bei abgelaufener client_id einmal neu holen."""
    global client_id
    for _ in range(2):
        client_id = client_id or find_client_id()
        sep = "&" if "?" in url else "?"
        try:
            return json.loads(fetch(url + sep + urlencode({**params, "client_id": client_id})))
        except HTTPError as e:
            if e.code not in (401, 403):
                raise
            client_id = None
    raise RuntimeError("SoundCloud verweigert den Zugriff")


def get_ytm():
    global _ytm
    with ytm_lock:
        if _ytm is None:
            from ytmusicapi import YTMusic
            _ytm = YTMusic()
        return _ytm


def usable(t):
    """Nur volle, unverschlüsselte Streams (keine Vorschau, kein DRM)."""
    if t.get("policy") in ("SNIP", "BLOCK"):
        return []
    return [x for x in (t.get("media") or {}).get("transcodings", [])
            if not x.get("snipped") and x["format"]["protocol"] in ("progressive", "hls")]


def info(t):
    """Datum, Plays, Likes und Kommentare als kurzer Text fürs Album-Feld."""
    date = (t.get("release_date") or t.get("display_date") or t.get("created_at") or "")[:10]
    parts = ["SoundCloud"]
    if date:
        parts.append(".".join(reversed(date.split("-"))))
    for field, label in (("playback_count", "Plays"), ("likes_count", "Likes"),
                         ("comment_count", "Kommentare")):
        if t.get(field) is not None:
            parts.append(f"{t[field]:,} {label}".replace(",", "."))
    return " · ".join(parts)


def to_track(t, dl=False):
    art = t.get("artwork_url")
    tid = str(t["id"])
    prefix = f"{BASE}/{KEY}/dl" if dl else f"{BASE}/{KEY}"
    return {
        "id": tid,
        "title": t["title"],
        "artist": (t.get("publisher_metadata") or {}).get("artist")
                  or (t.get("user") or {}).get("username", "Unbekannt"),
        "album": info(t),
        "duration": round(t["duration"] / 1000),
        "artworkURL": art.replace("-large", "-t500x500") if art else None,
        "format": "mp3",
        "audioQuality": "HIGH",
        "source": "soundcloud",
        "downloadUrl": f"{prefix}/download/{quote(tid, safe='')}" if BASE and KEY else None,
    }


def parse_duration_sec(val):
    if isinstance(val, (int, float)):
        return int(val)
    if not val or not isinstance(val, str):
        return 0
    parts = [int(p) for p in val.split(":") if p.isdigit()]
    if not parts:
        return 0
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def ytm_to_track(item, dl=False):
    vid = item.get("videoId")
    if not vid:
        return None
    tid = f"yt_{vid}"
    thumbs = item.get("thumbnails") or []
    art = thumbs[-1].get("url") if thumbs else None
    artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name")) or "Unbekannt"
    album_name = (item.get("album") or {}).get("name") or "YT Music"
    prefix = f"{BASE}/{KEY}/dl" if dl else f"{BASE}/{KEY}"
    return {
        "id": tid,
        "title": item.get("title") or vid,
        "artist": artists,
        "album": f"YT Music · {album_name}",
        "duration": parse_duration_sec(item.get("length") or item.get("duration")),
        "artworkURL": art,
        "format": "mp3",
        "audioQuality": "HIGH",
        "source": "ytmusic",
        "downloadUrl": f"{prefix}/download/{quote(tid, safe='')}" if BASE and KEY else None,
    }


def search_ytm(q, dl=False, limit=15):
    if not INCLUDE_YTM or not q:
        return []
    try:
        yt = get_ytm()
        seen, out = set(), []
        for kind in ("songs", "videos"):
            for r in yt.search(q, filter=kind, limit=limit):
                vid = r.get("videoId")
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                tr = ytm_to_track(r, dl=dl)
                if tr:
                    out.append(tr)
                if len(out) >= limit:
                    break
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print("Fehler: YT-Music-Suche:", e, flush=True)
        return []


def free(t):
    """Künstler hat den Download selbst freigegeben."""
    return bool(t.get("downloadable") and t.get("has_downloads_left", True))


def ffmpeg_path():
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def is_yt_id(track_id):
    return track_id.startswith("yt_") and len(track_id) > 3


def yt_video_id(track_id):
    return track_id[3:]


def track_url(track_id):
    if is_yt_id(track_id):
        return f"https://music.youtube.com/watch?v={yt_video_id(track_id)}"
    try:
        t = sc(f"{API}/tracks/{track_id}")
        if t.get("permalink_url"):
            return t["permalink_url"]
    except Exception:
        pass
    return f"https://soundcloud.com/tracks/{track_id}"


def fetch_download(track_id):
    os.makedirs(DL_DIR, exist_ok=True)
    tag = f"[{yt_video_id(track_id) if is_yt_id(track_id) else track_id}].mp3"
    existing = [
        os.path.join(DL_DIR, f) for f in os.listdir(DL_DIR)
        if f.endswith(".mp3") and tag in f
    ]
    if existing:
        return existing[0]

    with dl_lock:
        existing = [
            os.path.join(DL_DIR, f) for f in os.listdir(DL_DIR)
            if f.endswith(".mp3") and tag in f
        ]
        if existing:
            return existing[0]

        cmd = [
            YTDLP, "--no-playlist", "--no-progress",
            "-x", "--audio-format", "mp3", "--audio-quality", "0",
            "-o", os.path.join(DL_DIR, "%(title)s [%(id)s].%(ext)s"),
        ]
        ff = ffmpeg_path()
        if ff:
            cmd += ["--ffmpeg-location", ff]
        cmd.append(track_url(track_id))
        subprocess.run(cmd, check=True, timeout=300)

        files = [
            os.path.join(DL_DIR, f) for f in os.listdir(DL_DIR)
            if f.endswith(".mp3") and tag in f
        ]
        if not files:
            raise RuntimeError("Download-Datei nicht gefunden")
        return files[0]


def yt_stream_url(track_id):
    cmd = [YTDLP, "--no-playlist", "-f", "bestaudio[ext=m4a]/bestaudio/best", "-g", track_url(track_id)]
    out = subprocess.check_output(cmd, text=True, timeout=60).strip().splitlines()
    if not out:
        raise RuntimeError("Kein YT-Stream gefunden")
    return out[0]


def stream(track_id, only_free=False):
    if is_yt_id(track_id):
        if only_free:
            return None
        url = yt_stream_url(track_id)
        codec = "aac" if "m4a" in url or "mp4" in url else "mp3"
        return {"url": url, "format": codec, "codec": codec, "quality": "HIGH", "manifest": "none"}

    t = sc(f"{API}/tracks/{track_id}")
    options = usable(t) if not only_free or free(t) else []
    if not options:
        return None
    pick = next((x for x in options if x["format"]["protocol"] == "progressive"), options[0])
    link = sc(pick["url"], track_authorization=t.get("track_authorization", ""))["url"]
    mime = pick["format"].get("mime_type", "")
    codec = "mp3" if "mpeg" in mime else "opus" if "opus" in mime else "aac"
    hls = pick["format"]["protocol"] == "hls"
    if hls and codec == "aac" or not hls:
        links[track_id] = (time.time() + 300, link)
        link = f"{BASE}/{KEY}/audio/{quote(track_id, safe='')}"
    return {"url": link, "format": codec, "codec": codec, "quality": "HIGH",
            "manifest": "hls" if "/audio/" not in link else "none"}


def buffered(track_id, playlist):
    """HLS-Häppchen kurzzeitig zu einer spulbaren M4A zusammensetzen."""
    path = os.path.join(CACHE, track_id + ".m4a")
    with lock:
        if not os.path.exists(path):
            ff = ffmpeg_path()
            if not ff:
                raise RuntimeError("Kein ffmpeg verfügbar")
            subprocess.run([ff, "-y", "-loglevel", "error",
                            "-i", playlist, "-vn", "-c", "copy", "-movflags", "+faststart",
                            "-f", "mp4", path + ".part"], check=True, timeout=60)
            os.replace(path + ".part", path)
            old = sorted((os.path.join(CACHE, f) for f in os.listdir(CACHE)), key=os.path.getmtime)
            for f in old[:-3]:
                os.remove(f)
    return path


def valid_track_id(tid):
    return tid.isdigit() or bool(re.fullmatch(r"yt_[A-Za-z0-9_-]{6,20}", tid))


def route(path):
    url = urlsplit(path)
    if url.path == "/health":
        return 200, {"ok": True}
    parts = url.path.strip("/").split("/")
    if not KEY or parts[0] != KEY:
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
        q = parse_qs(url.query).get("q", [""])[0].strip()
        sc_tracks = []
        if q:
            found = sc(f"{API}/search/tracks", q=q, limit=25)["collection"]
            found = [t for t in found if usable(t) and (not dl or free(t))]
            sc_tracks = [to_track(t, dl=dl) for t in found]
        yt_tracks = [] if dl else search_ytm(q, dl=dl, limit=15)
        mixed = []
        for i in range(max(len(sc_tracks), len(yt_tracks))):
            if i < len(sc_tracks):
                mixed.append(sc_tracks[i])
            if i < len(yt_tracks):
                mixed.append(yt_tracks[i])
        return 200, {"tracks": mixed, "albums": [], "artists": [], "playlists": []}
    if len(rest) == 2 and rest[0] == "stream" and valid_track_id(rest[1]):
        result = stream(rest[1], dl)
        return (200, result) if result else (404, {"error": "kein voller Stream"})
    return 404, {"error": "not found"}


def parse_download_id(path):
    parts = urlsplit(path).path.strip("/").split("/")
    if not KEY or parts[:1] != [KEY]:
        return None
    rest = parts[1:]
    if rest[:1] == ["dl"]:
        rest = rest[1:]
    if len(rest) == 2 and rest[0] == "download" and valid_track_id(rest[1]):
        return rest[1]
    return None


class Handler(BaseHTTPRequestHandler):
    def download(self, track_id):
        path = fetch_download(track_id)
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

    def audio(self, track_id):
        """MP3 weiterreichen, inklusive Range-Anfragen zum Spulen."""
        if links.get(track_id, (0, ""))[0] < time.time():
            stream(track_id)
        if ".m3u8" in links[track_id][1]:
            return self.send_file(buffered(track_id, links[track_id][1]))
        headers = dict(UA)
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        req = Request(links[track_id][1], headers=headers, method=self.command)
        try:
            upstream = urlopen(req, timeout=20)
        except HTTPError as e:
            upstream = e
            links.pop(track_id, None)
        with upstream:
            self.send_response(upstream.status if hasattr(upstream, "status") else upstream.code)
            for name in ("Content-Type", "Content-Length", "Content-Range"):
                if upstream.headers.get(name):
                    self.send_header(name, upstream.headers[name])
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if self.command == "GET":
                try:
                    shutil.copyfileobj(upstream, self.wfile)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    def send_file(self, path):
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            start, end, status = 0, size - 1, 200
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and any(m.groups()):
                a, b = m.groups()
                if a:
                    start, end = int(a), min(int(b), end) if b else end
                else:
                    start = max(size - int(b), 0)
                status = 206
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            self.send_response(status)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "GET":
                f.seek(start)
                left = end - start + 1
                try:
                    while left and (chunk := f.read(min(left, 65536))):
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
        if KEY and len(parts) == 3 and parts[:2] == [KEY, "audio"] and valid_track_id(parts[2]):
            try:
                self.audio(parts[2])
            except Exception as e:
                print("Fehler:", e, flush=True)
                self.send_error(502)
            return

        dl_id = parse_download_id(self.path)
        if dl_id:
            try:
                self.download(dl_id)
            except Exception as e:
                print("Fehler: Download:", e, flush=True)
                self.send_error(502)
            return

        try:
            status, data = route(self.path)
        except Exception as e:
            print("Fehler:", e, flush=True)
            status, data = 502, {"error": str(e)}
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Handler).serve_forever()
