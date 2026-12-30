"""SoundCloud-Quelle für BitChord (inoffiziell, nur privat)."""
import json, os, re, shutil, subprocess, tempfile, threading, time, unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen

API = "https://api-v2.soundcloud.com"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/140.0"}
KEY = os.environ.get("ADDON_KEY", "")
YTDLP_BIN = os.environ.get("YTDLP_BIN", "yt-dlp")
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", os.path.join(os.getcwd(), "downloads"))
client_id = None
BASE = os.environ.get("RENDER_EXTERNAL_URL", "")
lock = threading.Lock()
dl_lock = threading.Lock()
dl_inflight = {}  # track_id -> Event
dl_files = {}     # track_id -> absoluter Dateipfad
CACHE = tempfile.mkdtemp()
links = {}  # track_id -> (Ablaufzeit, MP3-Link)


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
        "downloadUrl": f"{prefix}/download/{tid}" if BASE and KEY else None,
    }


VARIANTS = {"remix", "slowed", "sped", "speed", "nightcore", "reverb", "edit", "bootleg",
            "cover", "live", "mashup", "hoodtrap", "instrumental", "extended"}
FILLER = {"official", "video", "audio", "music", "lyrics", "hd", "feat", "ft", "and", "the", "x"}


def words(text):
    text = unicodedata.normalize("NFKD", text).lower()
    return set(re.findall(r"[^\W_]+", text)) - FILLER


def youtube_songs(q):
    """Titel und Künstler der YouTube-Treffer als Wortmengen."""
    from ytmusicapi import YTMusic
    yt, found = YTMusic(), []
    for kind in ("songs", "videos"):
        for r in yt.search(q, filter=kind, limit=40):
            artists = " ".join(a["name"] for a in r.get("artists") or [])
            found.append(words(f'{r.get("title", "")} {artists}'))
    return found


def on_youtube(t, yt):
    info_track = to_track(t)
    title = info_track["title"]
    need = words(title if " - " in title else f'{title} {info_track["artist"]}')
    return any(need <= w and need & VARIANTS == w & VARIANTS for w in yt)


def free(t):
    """Künstler hat den Download selbst freigegeben."""
    return bool(t.get("downloadable") and t.get("has_downloads_left", True))


def ffmpeg_bin():
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def track_source_url(track_id):
    """Permalink oder Fallback-URL für yt-dlp ermitteln."""
    try:
        t = sc(f"{API}/tracks/{track_id}")
        if t.get("permalink_url"):
            return t["permalink_url"]
    except Exception:
        pass
    return f"https://soundcloud.com/tracks/{track_id}"


def download_with_ytdlp(track_id):
    """Lädt Track/Quelle per yt-dlp als MP3 in DOWNLOAD_DIR und gibt den Pfad zurück."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    with dl_lock:
        existing = dl_files.get(track_id)
        if existing and os.path.exists(existing):
            return existing
        event = dl_inflight.get(track_id)
        owner = event is None
        if owner:
            event = threading.Event()
            dl_inflight[track_id] = event

    if not owner:
        event.wait(timeout=300)
        path = dl_files.get(track_id)
        if path and os.path.exists(path):
            return path
        raise RuntimeError("Paralleler Download fehlgeschlagen")

    try:
        url = track_source_url(track_id)
        out_tmpl = os.path.join(DOWNLOAD_DIR, "%(title)s [%(id)s].%(ext)s")
        cmd = [
            YTDLP_BIN,
            "--no-playlist",
            "--no-progress",
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--add-metadata",
            "-o", out_tmpl,
        ]
        ff = ffmpeg_bin()
        if ff:
            cmd += ["--ffmpeg-location", ff]
        cmd.append(url)

        subprocess.run(cmd, check=True, timeout=300)

        # Passende MP3-Datei zur track_id finden
        matches = [
            os.path.join(DOWNLOAD_DIR, f)
            for f in os.listdir(DOWNLOAD_DIR)
            if f.endswith(".mp3") and f"[{track_id}].mp3" in f
        ]
        if not matches:
            matches = sorted(
                (os.path.join(DOWNLOAD_DIR, f) for f in os.listdir(DOWNLOAD_DIR) if f.endswith(".mp3")),
                key=os.path.getmtime,
                reverse=True,
            )
        if not matches:
            raise RuntimeError("yt-dlp hat keine MP3-Datei erzeugt")

        chosen = matches[0]
        with dl_lock:
            dl_files[track_id] = chosen
        return chosen
    finally:
        with dl_lock:
            dl_inflight.pop(track_id, None)
            event.set()


def stream(track_id, only_free=False):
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
        link = f"{BASE}/{KEY}/audio/{track_id}"
    return {"url": link, "format": codec, "codec": codec, "quality": "HIGH",
            "manifest": "hls" if "/audio/" not in link else "none"}


def buffered(track_id, playlist):
    """HLS-Häppchen kurzzeitig zu einer spulbaren M4A zusammensetzen."""
    path = os.path.join(CACHE, track_id + ".m4a")
    with lock:
        if not os.path.exists(path):
            ff = ffmpeg_bin()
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
            "id": "local.soundcloud.free" if dl else "local.soundcloud.addon",
            "name": "SoundCloud Downloads" if dl else "SoundCloud",
            "version": "1.1.0",
            "resources": ["search", "stream", "download"],
            "types": ["track"],
            "contentType": "music",
            "allowDownloads": 1,
        }
    if rest == ["search"]:
        q = parse_qs(url.query).get("q", [""])[0].strip()
        found = sc(f"{API}/search/tracks", q=q, limit=30)["collection"] if q else []
        found = [t for t in found if usable(t) and (not dl or free(t))]
        if found and not dl:
            try:
                yt = youtube_songs(q)
                found = [t for t in found if not on_youtube(t, yt)]
            except Exception as e:
                print("Fehler: YouTube-Abgleich:", e, flush=True)
        return 200, {
            "tracks": [to_track(t, dl=dl) for t in found],
            "albums": [], "artists": [], "playlists": [],
        }
    if len(rest) == 2 and rest[0] == "stream" and rest[1].isdigit():
        result = stream(rest[1], dl)
        return (200, result) if result else (404, {"error": "kein voller Stream"})
    return 404, {"error": "not found"}


class Handler(BaseHTTPRequestHandler):
    def send_download(self, track_id):
        path = download_with_ytdlp(track_id)
        filename = os.path.basename(path)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename*=UTF-8\'\'{quote(filename)}')
        self.end_headers()
        if self.command == "GET":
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

    def do_GET(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        if KEY and len(parts) == 3 and parts[:2] == [KEY, "audio"] and parts[2].isdigit():
            try:
                self.audio(parts[2])
            except Exception as e:
                print("Fehler:", e, flush=True)
                self.send_error(502)
            return
        if KEY and len(parts) == 3 and parts[:2] == [KEY, "download"] and parts[2].isdigit():
            try:
                self.send_download(parts[2])
            except Exception as e:
                print("Fehler: Download:", e, flush=True)
                self.send_error(502)
            return
        if KEY and len(parts) == 4 and parts[:3] == [KEY, "dl", "download"] and parts[3].isdigit():
            try:
                self.send_download(parts[3])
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
