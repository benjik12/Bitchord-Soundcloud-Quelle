"""SoundCloud-Quelle für BitChord (inoffiziell, nur privat). Ohne Zusatzpakete."""
import json, os, re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

API = "https://api-v2.soundcloud.com"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/140.0"}
KEY = os.environ.get("ADDON_KEY", "")
client_id = None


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


def to_track(t):
    art = t.get("artwork_url")
    return {
        "id": str(t["id"]),
        "title": t["title"],
        "artist": (t.get("publisher_metadata") or {}).get("artist")
                  or (t.get("user") or {}).get("username", "Unbekannt"),
        "album": "SoundCloud",
        "duration": round(t["duration"] / 1000),
        "artworkURL": art.replace("-large", "-t500x500") if art else None,
        "format": "mp3",
        "audioQuality": "HIGH",
    }


def stream(track_id):
    t = sc(f"{API}/tracks/{track_id}")
    options = usable(t)
    if not options:
        return None
    pick = sorted(options, key=lambda x: (x["format"]["protocol"] != "hls", "opus" in x["format"].get("mime_type", "")))[0]
    link = sc(pick["url"], track_authorization=t.get("track_authorization", ""))["url"]
    mime = pick["format"].get("mime_type", "")
    codec = "mp3" if "mpeg" in mime else "opus" if "opus" in mime else "aac"
    return {"url": link, "format": codec, "codec": codec, "quality": "HIGH",
            "manifest": "hls" if pick["format"]["protocol"] == "hls" else "none"}


def route(path):
    url = urlsplit(path)
    if url.path == "/health":
        return 200, {"ok": True}
    parts = url.path.strip("/").split("/")
    if not KEY or parts[0] != KEY:
        return 404, {"error": "not found"}
    rest = parts[1:]
    if rest == ["manifest.json"]:
        return 200, {"id": "local.soundcloud.addon", "name": "SoundCloud", "version": "1.0.0",
                     "resources": ["search", "stream"], "types": ["track"],
                     "contentType": "music", "allowDownloads": 0}
    if rest == ["search"]:
        q = parse_qs(url.query).get("q", [""])[0].strip()
        found = sc(f"{API}/search/tracks", q=q, limit=30)["collection"] if q else []
        return 200, {"tracks": [to_track(t) for t in found if usable(t)],
                     "albums": [], "artists": [], "playlists": []}
    if len(rest) == 2 and rest[0] == "stream" and rest[1].isdigit():
        result = stream(rest[1])
        return (200, result) if result else (404, {"error": "kein voller Stream"})
    return 404, {"error": "not found"}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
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
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # Pfad enthält den Key, deshalb nicht loggen


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 10000))), Handler).serve_forever()
