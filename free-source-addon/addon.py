#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stremio addon: free sources (DarkNama / CCloud backend), no login.

Same catalogue API is used by both apps (server-hi-speed-iran.info/api, key 4F5A...).
Media files sit on plain-HTTP CDN hosts that are unreachable through the local TUN
(fake-IP DNS), so every stream URL is served through this local proxy which resolves
the real IP over DoH, sends the proper Host header and forwards Range requests.

Routes:
  /                 small status page
  /manifest.json    Stremio manifest
  /stream/{type}/{id}.json
  /v?u=<b64url>     media proxy (Range aware)
  /health
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("DN_PORT", "7100"))
DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(exist_ok=True)

API = "https://server-hi-speed-iran.info"
API_HELPERS = ["https://hostinnegar.com", "https://windowsdiba.info"]
KEY = "4F5A9C3D9A86FA54EACEDDD635185"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
ADDON_ID = "com.free.direct"
ADDON_NAME = "سورس آزاد"
ADDON_VERSION = "0.1.0"

FA_ORDINAL = {
    1: "اول", 2: "دوم", 3: "سوم", 4: "چهارم", 5: "پنجم", 6: "ششم", 7: "هفتم",
    8: "هشتم", 9: "نهم", 10: "دهم", 11: "یازدهم", 12: "دوازدهم", 13: "سیزدهم",
    14: "چهاردهم", 15: "پانزدهم", 16: "شانزدهم", 17: "هفدهم", 18: "هجدهم",
    19: "نوزدهم", 20: "بیستم", 21: "بیست‌ویکم", 22: "بیست‌ودوم", 23: "بیست‌وسوم",
    24: "بیست‌وچهارم", 25: "بیست‌وپنجم",
}

# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #


def http_get(url: str, timeout: int = 25, headers: dict | None = None):
    hdrs = {"User-Agent": UA, "Accept": "application/json,text/html;q=0.9,*/*;q=0.8"}
    hdrs.update(headers or {})
    for attempt in range(3):
        base = API if attempt == 0 else API_HELPERS[min(attempt - 1, len(API_HELPERS) - 1)]
        u = url.replace(API, base) if attempt else url
        try:
            req = urllib.request.Request(u, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except Exception as exc:  # try the next host
            err = exc
    sys.stderr.write(f"[dn] get failed {url}: {err}\n")
    return 0, ""


def api_json(path: str, timeout: int = 25):
    st, text = http_get(API + path, timeout=timeout)
    if st != 200 or not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# DNS over HTTPS (the local TUN hands out 198.18.x fake IPs for CDN hosts)
# --------------------------------------------------------------------------- #
_doh_cache: dict[str, tuple[str, float]] = {}
_doh_lock = threading.Lock()
DOH_FALLBACK = {}


def resolve_real_ip(host: str) -> str:
    now = time.time()
    with _doh_lock:
        hit = _doh_cache.get(host)
        if hit and now - hit[1] < 900:
            return hit[0]
    ip = ""
    for doh in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        try:
            url = f"{doh}?name={urllib.parse.quote(host)}&type=A"
            req = urllib.request.Request(url, headers={"accept": "application/dns-json",
                                                       "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            for ans in data.get("Answer", []) or []:
                if ans.get("type") == 1 and re.match(r'^\d+\.\d+\.\d+\.\d+$', ans.get("data", "")):
                    ip = ans["data"]
                    break
            if ip:
                break
        except Exception:
            continue
    if not ip:
        try:
            ip = socket.gethostbyname(host)
        except Exception:
            ip = ""
    with _doh_lock:
        _doh_cache[host] = (ip, now)
    return ip


# --------------------------------------------------------------------------- #
# catalogue
# --------------------------------------------------------------------------- #


def cinemeta(type_: str, id_: str) -> dict:
    base = id_.split(":")[0]
    url = f"https://v3-cinemeta.strem.io/meta/{type_}/{base}.json"
    st, text = http_get(url, timeout=20)
    if st != 200:
        return {}
    try:
        return (json.loads(text) or {}).get("meta") or {}
    except Exception:
        return {}


def norm(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r'[^a-z0-9\u0600-\u06FF]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def search_api(query: str) -> list[dict]:
    data = api_json(f"/api/search/{urllib.parse.quote(query)}/{KEY}/")
    if not isinstance(data, dict):
        return []
    return data.get("posters") or []


def pick(pool: list[dict], names: list[str], year: str, want_series: bool):
    if not pool:
        return None
    typed = [p for p in pool if (p.get("type") == "serie") == want_series]
    pool = typed or pool
    wanted = [norm(n) for n in names if n]
    best, best_score = None, -1
    for p in pool:
        title = norm(p.get("title", ""))
        score = 0
        for w in wanted:
            if not w:
                continue
            if title == w:
                score += 100
            elif w in title or title in w:
                score += 60
        try:
            if year and str(p.get("year", "")) == year:
                score += 25
        except Exception:
            pass
        if (p.get("type") == "serie") == want_series:
            score += 10
        if score > best_score:
            best, best_score = p, score
    return best if best_score > 0 else None


# --------------------------------------------------------------------------- #
# streams
# --------------------------------------------------------------------------- #
def proxied(url: str) -> str:
    raw = base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")
    return f"http://127.0.0.1:{PORT}/v?u={raw}"


def quality_tag(q: str, url: str) -> str:
    t = (q or "") + " " + url
    for res in ("2160", "1080", "720", "480", "360"):
        if res in t:
            return res + "p"
    return ""


def lang_tag(quality_text: str, url: str) -> str:
    t = (quality_text or "") + " " + url
    if "دوبله" in t or "Dubbed" in t or "Dub" in t:
        return "دوبله فارسی"
    if "زیرنویس" in t or "Sub" in t or "SoftSub" in t or "HardSub" in t:
        return "زیرنویس فارسی"
    return ""


def make_stream(quality_text: str, src: dict) -> dict | None:
    url = (src.get("url") or "").strip()
    if not url.startswith("http"):
        return None
    q = quality_tag(quality_text, url)
    lang = lang_tag(quality_text, url)
    bits = [b for b in (lang, q) if b]
    name = ADDON_NAME + (" · " + q if q else "")
    return {
        "name": name,
        "title": " • ".join(bits) or "دانلود مستقیم",
        "url": proxied(url),
        "_src": url,  # stripped before sending
    }


def build_streams(type_: str, id_: str) -> list[dict]:
    meta = cinemeta(type_, id_)
    names = [n for n in [meta.get("name", ""), meta.get("original_title", "")] if n]
    year = str(meta.get("releaseInfo", "") or "")[:4]
    if not names:
        return []
    parts = id_.split(":")
    want_series = type_ == "series"
    season_no = int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None
    ep_no = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None

    pool: list[dict] = []
    for n in names[:2]:
        pool = search_api(n)
        if pool:
            break
    hit = pick(pool, names, year, want_series)
    if not hit:
        return []

    raw_sources: list[tuple[str, dict]] = []
    if not want_series:
        for s in hit.get("sources") or []:
            raw_sources.append((str(hit.get("title", "")), s))
    else:
        if season_no is None or ep_no is None:
            return []
        seasons = api_json(f"/api/season/by/serie/{hit['id']}/{KEY}/")
        if not isinstance(seasons, list):
            return []
        word = FA_ORDINAL.get(season_no, "")
        for sn in seasons:
            stitle = sn.get("title") or ""
            if word and word not in stitle:
                continue
            eps = sn.get("episodes") or []
            ep = None
            for e in eps:
                if str(e.get("title", "")).strip() == str(ep_no):
                    ep = e
                    break
            if ep is None and 0 < ep_no <= len(eps):
                ep = eps[ep_no - 1]
            if ep is None:
                continue
            for s in ep.get("sources") or []:
                raw_sources.append((stitle, s))

    streams, seen = [], set()
    for qtext, s in raw_sources:
        st = make_stream(qtext, s)
        if not st or st["_src"] in seen:
            continue
        seen.add(st["_src"])
        if want_series and season_no:
            st["title"] += f" • فصل {season_no} قسمت {ep_no}"
        streams.append(st)
    order = {"2160": 0, "1080": 1, "720": 2, "480": 3, "360": 4}
    streams.sort(key=lambda x: order.get(x["name"].split("·")[-1].strip().rstrip("p"), 9))
    for s in streams:
        s.pop("_src", None)
    return streams


# --------------------------------------------------------------------------- #
# media proxy
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "FreeSourceAddon/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[dn] %s - %s\n" % (self.address_string(), fmt % args))
        try:
            with open(DATA_DIR / "requests.log", "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        except Exception:
            pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    # ---------------- routes ---------------- #
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/manifest.json":
            return self._send(200, json.dumps(manifest(), ensure_ascii=False))
        if u.path == "/health":
            return self._send(200, json.dumps({"ok": True}))
        if u.path == "/v":
            return self._proxy(urllib.parse.parse_qs(u.query))
        if u.path.startswith("/stream/") and u.path.endswith(".json"):
            parts = urllib.parse.unquote(u.path).strip("/").split("/")
            if len(parts) == 3:
                _, type_, id_ = parts
                try:
                    streams = build_streams(type_, id_[:-5])
                except Exception as exc:
                    sys.stderr.write(f"[dn] stream error: {exc}\n")
                    streams = []
                return self._send(200, json.dumps({"streams": streams}, ensure_ascii=False))
        if u.path in ("/", "/index.html"):
            return self._send(200, index_page(), "text/html; charset=utf-8")
        return self._send(404, b"not found", "text/plain")

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/v":
            return self._proxy(urllib.parse.parse_qs(u.query), head_only=True)
        return self._send(404, b"", "text/plain")

    # ---------------- proxy ---------------- #
    def _proxy(self, qs, head_only=False):
        raw = (qs.get("u") or [""])[0]
        pad = "=" * (-len(raw) % 4)
        try:
            url = base64.urlsafe_b64decode(raw + pad).decode("utf-8")
        except Exception:
            return self._send(400, b"bad url", "text/plain")
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if not host:
            return self._send(400, b"bad host", "text/plain")
        scheme = parts.scheme or "http"
        port = parts.port or (443 if scheme == "https" else 80)
        path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
        path = urllib.parse.quote(path, safe="/%?=&:+(),;@!$'*~-._")

        headers = {
            "Host": parts.netloc,
            "User-Agent": UA,
            "Accept": "*/*",
            "Referer": "https://server-hi-speed-iran.info/",
            "Connection": "close",
        }
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng

        upstream = None
        try:
            if scheme == "https":
                upstream = http.client.HTTPSConnection(host, port, timeout=30,
                                                       context=ssl._create_unverified_context())
            else:
                ip = resolve_real_ip(host)
                upstream = http.client.HTTPConnection(ip or host, port, timeout=30)
                # never touch upstream.host: it is the dial target; the Host header is set below
            upstream.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
            for k, v in headers.items():
                upstream.putheader(k, v)
            upstream.endheaders()
            resp = upstream.getresponse()
        except Exception as exc:
            sys.stderr.write(f"[dn] proxy upstream fail {host}: {exc}\n")
            try:
                import traceback
                open(DATA_DIR / "proxy_err.log", "a", encoding="utf-8").write(
                    f"{time.strftime('%H:%M:%S')} {url} :: {traceback.format_exc()}\n")
            except Exception:
                pass
            try:
                upstream.close() if upstream else None
            except Exception:
                pass
            return self._send(502, b"upstream failed", "text/plain")

        try:
            self.send_response(resp.status)
            ctype = resp.getheader("Content-Type") or "application/octet-stream"
            self.send_header("Content-Type", ctype)
            for h in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
                v = resp.getheader(h)
                if v:
                    self.send_header(h, v)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            if head_only:
                return
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except Exception as exc:
            sys.stderr.write(f"[dn] proxy relay error: {exc}\n")
        finally:
            try:
                upstream.close()
            except Exception:
                pass
            self.close_connection = True


def manifest() -> dict:
    return {
        "id": ADDON_ID,
        "version": ADDON_VERSION,
        "name": ADDON_NAME,
        "description": "منابع رایگان فیلم و سریال فارسی (DarkNama / CCloud) بدون لاگین",
        "resources": ["stream"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {"configurable": False},
    }


def index_page() -> str:
    man = f"http://127.0.0.1:{PORT}/manifest.json"
    return f"""<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>سورس آزاد</title>
<style>body{{margin:0;background:#0c0f13;color:#e8eef5;font-family:Vazirmatn,Tahoma,system-ui,sans-serif;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:24px}}
main{{max-width:420px;width:100%}}h1{{font-size:1.35rem;margin:0 0 6px}}
p{{color:#8ea0b3;font-size:.9rem;margin:0 0 18px;line-height:1.8}}
a{{display:block;text-align:center;padding:12px;border-radius:12px;background:#1a222c;color:#e8eef5;
text-decoration:none}}code{{direction:ltr;display:block;text-align:center;color:#8ea0b3;font-size:.8rem;margin-top:10px}}</style>
</head><body><main><h1>سورس آزاد برای Stremio</h1>
<p>فیلم و سریال فارسی با زیرنویس و دوبله، بدون نیاز به حساب کاربری. فقط در Stremio نصبش کن.</p>
<a href="stremio://{man.replace('http://', '')}">نصب در Stremio</a>
<code>{man}</code></main></body></html>"""


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"[dn] free-source addon on http://127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
