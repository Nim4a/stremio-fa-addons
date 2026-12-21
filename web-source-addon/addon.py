#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stremio addon: web sources through the Vumeto embed player API (no login).

Flow per /stream request:
  1. Cinemeta -> TMDB id (meta.moviedb_id) + title
  2. GET  player.vumeto.live/embed/{movie|tv}/{tmdb}[/{s}/{e}]   -> session token + provider list
  3. GET  player.vumeto.live/_player/resolve?...&provider=ID    -> sources (directUrl preferred)
  4. Every HLS playlist is rewritten through /play and every segment/MP4 through /seg,
     because these CDNs ship MPEG-TS data behind .jpg/.png URLs (image mime types break
     the player) and because some hosts reject foreign ranges.

Endpoints:
  /                 status page
  /manifest.json
  /stream/{type}/{id}.json
  /play?u=<b64url>  HLS playlist rewriter
  /seg?u=<b64url>   binary relay (sniffs TS / MP4 / VTT, Range-aware)
  /health
"""
from __future__ import annotations

import base64
import http.client as httpclient
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("WS_PORT", "7101"))
DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(exist_ok=True)

PLAYER = "https://player.vumeto.live"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
ADDON_ID = "com.web.sources"
ADDON_NAME = "سورس وب"
ADDON_VERSION = "0.1.0"

PROVIDER_LABEL = {
    "stream-library": "Astra",
    "uwu": "Kumo",
    "moviebox-0930": "Orion",
    "streamm4u": "Flux",
    "vidy-miami": "Vega",
    "aniembed": "AniEmbed",
    "play4u": "Nova",
    "hdmoviepoint": "Atlas",
    "cinelite-vault": "Vault",
}

# --------------------------------------------------------------------------- #
# http helpers
# --------------------------------------------------------------------------- #


def http(url: str, headers: dict | None = None, timeout: int = 30) -> tuple[int, bytes]:
    hdrs = {"User-Agent": UA, "Accept": "*/*"}
    hdrs.update(headers or {})
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except Exception as exc:
        code = getattr(exc, "code", 0) or 0
        return code, b""


def cinemeta(type_: str, id_: str) -> dict:
    base = id_.split(":")[0]
    st, body = http(f"https://v3-cinemeta.strem.io/meta/{type_}/{base}.json", timeout=20)
    if st != 200:
        return {}
    try:
        return (json.loads(body) or {}).get("meta") or {}
    except Exception:
        return {}


def b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def unb64(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8")


# --------------------------------------------------------------------------- #
# player API
# --------------------------------------------------------------------------- #
_sessions: dict[str, tuple[str, list[str], float]] = {}
_sess_lock = threading.Lock()
SESS_TTL = 480


def get_session(embed_path: str) -> tuple[str, list[str]]:
    now = time.time()
    with _sess_lock:
        hit = _sessions.get(embed_path)
        if hit and now - hit[2] < SESS_TTL:
            return hit[0], hit[1]
    st, body = http(PLAYER + embed_path, timeout=30)
    text = body.decode("utf-8", "replace")
    tok = re.search(r'name="vumeto-session"\s+content="([^"]+)"', text)
    provs = re.search(r'data-providers="([^"]+)"', text)
    token = tok.group(1) if tok else ""
    providers = [p for p in (provs.group(1).split(",") if provs else []) if p]
    if token:
        with _sess_lock:
            _sessions[embed_path] = (token, providers, now)
    return token, providers


def resolve(embed_path: str, token: str, params: dict, provider: str) -> dict:
    q = urllib.parse.urlencode({**params, "provider": provider})
    st, body = http(f"{PLAYER}/_player/resolve?{q}",
                    headers={"X-Vumeto-Session": token, "Referer": PLAYER + embed_path,
                             "Origin": PLAYER, "Accept": "application/json"}, timeout=45)
    if st != 200 or not body:
        return {}
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return {}


def build_streams(type_: str, id_: str) -> list[dict]:
    meta = cinemeta(type_, id_)
    tmdb = meta.get("moviedb_id")
    if not tmdb:
        return []
    parts = id_.split(":")
    want_series = type_ == "series"
    params: dict[str, str] = {"type": "tv" if want_series else "movie", "id": str(tmdb)}
    embed_path = f"/embed/tv/{tmdb}/{parts[1]}/{parts[2]}" if want_series and len(parts) > 2 \
        else f"/embed/movie/{tmdb}"
    if want_series:
        if len(parts) < 3:
            return []
        params["season"], params["episode"] = parts[1], parts[2]

    token, providers = get_session(embed_path)
    if not providers:
        providers = ["stream-library", "uwu", "moviebox-0930", "vidy-miami"]

    streams: list[dict] = []
    seen: set[str] = set()
    for pid in providers:
        if pid in ("febbox", "cinelite-vault", "streamm4u", "aniembed") and pid not in providers[:6]:
            continue
        data = resolve(embed_path, token, params, pid)
        for src in data.get("sources") or []:
            url = src.get("directUrl") or ""
            if not url:
                raw = src.get("url") or ""
                if raw.startswith("/"):      # relay-only path, needs a lease we do not hold
                    continue
                url = raw
            if not url.startswith("http") or url in seen:
                continue
            seen.add(url)
            q = (src.get("quality") or "").strip()
            label = PROVIDER_LABEL.get(pid, pid)
            if re.search(r"\.m3u8(\?|$)", url) or "mpegurl" in (src.get("type") or "").lower():
                local = f"http://127.0.0.1:{PORT}/play?u={b64(url)}"
            else:
                local = f"http://127.0.0.1:{PORT}/seg?u={b64(url)}"
            subs = []
            for sub in src.get("subtitles") or []:
                su = sub.get("url") or ""
                if su.startswith("http"):
                    subs.append({"lang": (sub.get("lang") or "eng")[:3].lower() or "eng", "url": su})
            item = {
                "name": f"{ADDON_NAME} · {label}" + (f" · {q}" if q else ""),
                "title": f"{label} • {q or 'auto'}" + (" • دوبله/زیرنویس" if subs else ""),
                "url": local,
            }
            if subs:
                item["subtitles"] = subs
            streams.append(item)
    order = {"2160p": 0, "1080p": 1, "720p": 2, "480p": 3, "360p": 4}
    streams.sort(key=lambda x: order.get(x["name"].rsplit("·", 1)[-1].strip(), 9))
    return streams


# --------------------------------------------------------------------------- #
# playlist rewrite + relay
# --------------------------------------------------------------------------- #
def absolutize(base: str, ref: str) -> str:
    return urllib.parse.urljoin(base, ref)


def rewrite_playlist(text: str, base: str, extra: str = "") -> str:
    out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            # rewrite URI="..." attributes (keys, media renditions, maps)
            def repl(m):
                u = absolutize(base, m.group(2))
                ep = "play" if re.search(r"\.m3u8(\?|$)", u) else "seg"
                return f'{m.group(1)}"http://127.0.0.1:{PORT}/{ep}?u={b64(u)}{extra}"'
            out.append(re.sub(r'(URI=)"([^"]+)"', repl, line))
            continue
        u = absolutize(base, s)
        ep = "play" if re.search(r"\.m3u8(\?|$)", u) else "seg"
        out.append(f"http://127.0.0.1:{PORT}/{ep}?u={b64(u)}{extra}")
    return "\n".join(out) + "\n"


def sniff_ctype(first: bytes, upstream: str) -> str:
    if first[:1] == b"\x47":
        return "video/mp2t"
    if first[4:8] == b"ftyp":
        return "video/mp4"
    if first[:6] in (b"WEBVTT", b"#EXTM3"):
        return "text/vtt" if first[:6] == b"WEBVTT" else "application/vnd.apple.mpegurl"
    if first[:3] == b"ID3":
        return "video/mp2t"
    if "mpegurl" in upstream.lower():
        return "application/vnd.apple.mpegurl"
    if upstream:
        return upstream
    return "application/octet-stream"


def open_upstream(url: str, headers: dict, timeout: int = 40):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        conn = httpclient.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout,
                                           context=ssl._create_unverified_context())
    else:
        conn = httpclient.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
    path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
    conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
    for k, v in headers.items():
        conn.putheader(k, v)
    conn.endheaders()
    return conn, conn.getresponse()


class Handler(BaseHTTPRequestHandler):
    server_version = "WebSourcesAddon/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[ws] %s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="application/json; charset=utf-8", head_only=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def do_HEAD(self):
        self._route(True)

    def do_GET(self):
        self._route(False)

    def _route(self, head_only: bool):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/manifest.json":
            return self._send(200, json.dumps(manifest(), ensure_ascii=False), head_only=head_only)
        if u.path == "/health":
            return self._send(200, json.dumps({"ok": True}), head_only=head_only)
        if u.path == "/play":
            return self._play(qs, head_only)
        if u.path == "/seg":
            return self._seg(qs, head_only)
        if u.path.startswith("/stream/") and u.path.endswith(".json"):
            parts = urllib.parse.unquote(u.path).strip("/").split("/")
            if len(parts) == 3:
                _, type_, id_ = parts
                try:
                    streams = build_streams(type_, id_[:-5])
                except Exception as exc:
                    sys.stderr.write(f"[ws] stream error: {exc}\n")
                    streams = []
                return self._send(200, json.dumps({"streams": streams}, ensure_ascii=False),
                                  head_only=head_only)
        if u.path in ("/", "/index.html"):
            return self._send(200, index_page(), "text/html; charset=utf-8", head_only=head_only)
        return self._send(404, b"not found", "text/plain", head_only=head_only)

    # ---------------- /play ---------------- #
    def _play(self, qs, head_only=False):
        try:
            url = unb64((qs.get("u") or [""])[0])
        except Exception:
            return self._send(400, b"bad url", "text/plain")
        _p = urllib.parse.urlsplit(url)
        headers = {"Host": _p.netloc, "User-Agent": UA, "Accept": "*/*",
                   "Referer": PLAYER + "/", "Connection": "close"}
        try:
            conn, resp = open_upstream(url, headers)
            body = resp.read()
            conn.close()
        except Exception as exc:
            sys.stderr.write(f"[ws] play fetch fail {url[:80]}: {exc}\n")
            return self._send(502, b"playlist failed", "text/plain")
        if resp.status >= 400:
            return self._send(resp.status, b"upstream refused", "text/plain")
        text = body.decode("utf-8", "replace")
        rewritten = rewrite_playlist(text, url)
        return self._send(200, rewritten, "application/vnd.apple.mpegurl", head_only=head_only)

    # ---------------- /seg ---------------- #
    def _seg(self, qs, head_only=False):
        try:
            url = unb64((qs.get("u") or [""])[0])
        except Exception:
            return self._send(400, b"bad url", "text/plain")
        ref = urllib.parse.urlsplit(url)
        headers = {"Host": ref.netloc, "User-Agent": UA, "Accept": "*/*",
                   "Referer": f"{ref.scheme}://{ref.netloc}/", "Connection": "close"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            conn, resp = open_upstream(url, headers)
        except Exception as exc:
            sys.stderr.write(f"[ws] seg upstream fail {url[:80]}: {exc}\n")
            return self._send(502, b"upstream failed", "text/plain")

        try:
            first = resp.read(65536)
            ctype = sniff_ctype(first, resp.getheader("Content-Type") or "")
            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            for h in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
                v = resp.getheader(h)
                if v:
                    self.send_header(h, v)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                if first:
                    self.wfile.write(first)
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as exc:
            sys.stderr.write(f"[ws] seg relay error: {exc}\n")
        finally:
            try:
                conn.close()
            except Exception:
                pass
            self.close_connection = True


def manifest() -> dict:
    return {
        "id": ADDON_ID,
        "version": ADDON_VERSION,
        "name": ADDON_NAME,
        "description": "منابع وب (پلیر Vumeto) بدون لاگین: فیلم و سریال با کیفیت‌های مختلف",
        "resources": ["stream"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {"configurable": False},
    }


def index_page() -> str:
    man = f"http://127.0.0.1:{PORT}/manifest.json"
    return f"""<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>سورس وب</title>
<style>body{{margin:0;background:#0c0f13;color:#e8eef5;font-family:Vazirmatn,Tahoma,system-ui,sans-serif;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:24px}}
main{{max-width:420px;width:100%}}h1{{font-size:1.35rem;margin:0 0 6px}}
p{{color:#8ea0b3;font-size:.9rem;margin:0 0 18px;line-height:1.8}}
a{{display:block;text-align:center;padding:12px;border-radius:12px;background:#1a222c;color:#e8eef5;
text-decoration:none}}code{{direction:ltr;display:block;text-align:center;color:#8ea0b3;font-size:.8rem;margin-top:10px}}</style>
</head><body><main><h1>سورس وب برای Stremio</h1>
<p>فیلم و سریال بدون لاگین، از طریق پلیر وب. فقط در Stremio نصبش کن.</p>
<a href="stremio://{man.replace('http://', '')}">نصب در Stremio</a>
<code>{man}</code></main></body></html>"""


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"[ws] web-source addon on http://127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
