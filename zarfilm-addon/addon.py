#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stremio addon for zarfilm.com (local, with its own login page).

Serves:
  /                 login / status page (Persian RTL)
  /captcha?ctx=ID   proxied zarfilm captcha image
  /manifest.json    Stremio manifest
  /stream/{type}/{id}.json
  /debug?path=/...  raw fetch with the stored session (diagnostics)
"""
from __future__ import annotations

import html
import http.cookiejar as cj
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
SESSION_FILE = DATA_DIR / "session.json"
PORT = int(os.environ.get("ZF_PORT", "7099"))

SITE = "https://zarfilm.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UA_APP = "Dart/3.6 (dart:io)"   # the site counts an app-flavoured login as a device, not a web session
ADDON_ID = "com.zarfilm.stremio"
ADDON_NAME = "زارفیلم"
ADDON_VERSION = "0.1.0"

# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #
_lock = threading.Lock()
STATE = {
    "cookies": [],          # list of cookie dicts for zarfilm.com
    "username": "",
    "display_name": "",
    "logged_in": False,
    "subscription": None,   # True / False / None (unknown)
    "checked_at": 0,
    "last_error": "",
}


def load_state() -> None:
    if SESSION_FILE.exists():
        try:
            data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
            STATE.update(data)
        except Exception as exc:  # corrupted file: start clean
            STATE["last_error"] = f"state load: {exc}"


def save_state() -> None:
    SESSION_FILE.write_text(json.dumps(STATE, ensure_ascii=False, indent=1), encoding="utf-8")


# --------------------------------------------------------------------------- #
# tiny HTTP client with a cookie jar
# --------------------------------------------------------------------------- #
class Client:
    def __init__(self, cookie_list=None):
        self.jar = cj.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar),
        )
        for c in cookie_list or []:
            self.add_cookie(c)

    def add_cookie(self, c: dict) -> None:
        expiry = int(c.get("expires") or 0) or None
        self.jar.set_cookie(cj.Cookie(
            version=0, name=c["name"], value=c["value"],
            port=None, port_specified=False,
            domain=c.get("domain", ".zarfilm.com"), domain_specified=True, domain_initial_dot=True,
            path=c.get("path", "/"), path_specified=True,
            secure=bool(c.get("secure", True)),
            expires=expiry, discard=expiry is None,
            comment=None, comment_url=None, rest={"HttpOnly": None}, rfc2109=False,
        ))

    def cookies(self) -> list:
        out = []
        for c in self.jar:
            out.append({"name": c.name, "value": c.value, "domain": c.domain,
                        "path": c.path, "secure": c.secure, "expires": c.expires or 0})
        return out

    def cookie_header(self) -> str:
        return "; ".join(f"{c.name}={c.value}" for c in self.jar if "zarfilm" in (c.domain or ""))

    def request(self, url, data=None, headers=None, timeout=30, method=None):
        hdrs = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.8",
            "Referer": SITE + "/",
        }
        hdrs.update(headers or {})
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            status = exc.code
            ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        except Exception as exc:
            return 0, "", f"{type(exc).__name__}: {exc}"
        try:
            text = raw.decode("utf-8", "replace")
        except Exception:
            text = raw.decode("latin1", "replace")
        return status, text, ctype


def session_client() -> Client:
    return Client(STATE.get("cookies") or [])


# --------------------------------------------------------------------------- #
# login flow
# --------------------------------------------------------------------------- #
_pending: dict[str, dict] = {}


def start_login() -> dict:
    """Fetch the login page, keep nonce + captcha key + captcha bytes under ctx."""
    cl = Client()
    status, text, _ = cl.request(f"{SITE}/account/?tab=login")
    if status != 200:
        raise RuntimeError(f"login page http {status}")
    nonce = re.search(r'name="security_login"\s+value="([^"]+)"', text)
    ckey = re.search(r'name="captcha_key"\s+value="([^"]+)"', text)
    if not (nonce and ckey):
        raise RuntimeError("login form not found (site markup changed?)")
    ctx = secrets.token_urlsafe(12)
    img, ctype = b"", "image/png"
    st, body, ctype = cl.request(
        f"{SITE}/account/?auth_captcha={ckey.group(1)}&scope=login",
        headers={"Accept": "image/avif,image/webp,image/png,*/*;q=0.8"},
    )
    # binary-safe: re-fetch via opener so cookie jar stays the same
    try:
        with cl.opener.open(urllib.request.Request(
                f"{SITE}/account/?auth_captcha={ckey.group(1)}&scope=login",
                headers={"User-Agent": UA_APP, "Referer": f"{SITE}/account/?tab=login"}), timeout=30) as r:
            img = r.read()
            ctype = r.headers.get("Content-Type", "image/png")
    except Exception as exc:
        raise RuntimeError(f"captcha fetch failed: {exc}")
    with _lock:
        # keep only the freshest few pending contexts
        now = time.time()
        for k in list(_pending):
            if now - _pending[k].get("ts", 0) > 3600:
                _pending.pop(k, None)
        if len(_pending) > 40:
            for k in list(_pending)[: len(_pending) - 40]:
                _pending.pop(k, None)
        _pending[ctx] = {"nonce": nonce.group(1), "ckey": ckey.group(1),
                         "img": img, "ctype": ctype, "client": cl, "ts": time.time()}
    return {"ctx": ctx, "ckey": ckey.group(1)}


def _looks_logged_in(cl: Client) -> bool:
    return any(c.name.startswith("wordpress_logged_in") for c in cl.jar)


def finish_login(ctx: str, username: str, password: str, captcha: str) -> dict:
    with _lock:
        p = _pending.get(ctx)
    if not p:
        return {"ok": False, "message": "مهلت فرم ورود تمام شد؛ صفحه را دوباره باز کن."}
    cl: Client = p["client"]
    data = {
        "backto": "",
        "security_login": p["nonce"],
        "username": username,
        "password": password,
        "captcha_key": p["ckey"],
        "captcha": captcha.strip(),
        "logintosite": "true",
        "activatecode": "",
    }
    status, text, _ = cl.request(f"{SITE}/account/?tab=login", data=data, headers={"User-Agent": UA_APP})
    # site allows a single active web session: kick the old device and continue
    if not _looks_logged_in(cl) and "web_session_choice" in text:
        form = re.search(r'<form class="session".*?</form>', text, re.S)
        if form:
            fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form.group(0)))
            st2, text2, _ = cl.request(f"{SITE}/?web_session_choice=1", data=fields,
                                       headers={"Referer": f"{SITE}/account/?tab=login"})
            if not _looks_logged_in(cl) and _looks_logged_in(cl) is False:
                text = text2 or text
        if _looks_logged_in(cl):
            text = ""
    if not _looks_logged_in(cl):
        try:
            (DATA_DIR / "last_login.html").write_text(text, encoding="utf-8", errors="replace")
        except Exception:
            pass
        msg = re.search(r'class="message_response[^"]*"[^>]*>([^<]+)', text)
        title = re.search(r'<title>(.*?)</title>', text, re.S)
        d = {"cookies": [c.name for c in cl.jar], "len": len(text),
             "title": html.unescape(title.group(1).strip())[:120] if title else ""}
        (DATA_DIR / "last_login.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        reason = html.unescape(msg.group(1).strip()) if msg else f"ورود ناموفق (http {status})"
        return {"ok": False, "message": reason}
    # logged in
    with _lock:
        _pending.pop(ctx, None)
        STATE["cookies"] = cl.cookies()
        STATE["username"] = username
        STATE["logged_in"] = True
        STATE["last_error"] = ""
    who = fetch_account_info(cl)
    with _lock:
        STATE["display_name"] = who.get("name") or username
    check_subscription()
    with _lock:
        save_state()
    return {"ok": True, "message": "ورود موفق بود."}


def logout() -> None:
    with _lock:
        STATE.update({"cookies": [], "logged_in": False, "subscription": None,
                      "username": "", "display_name": "", "checked_at": 0})
        save_state()


def fetch_account_info(cl: Client | None = None) -> dict:
    cl = cl or session_client()
    st, text, _ = cl.request(f"{SITE}/account/")
    out = {}
    if st != 200:
        return out
    m = re.search(r'class="[^"]*accountlinkh[^"]*".*?<span[^>]*>([^<]+)</span>', text, re.S)
    if m:
        out["name"] = html.unescape(m.group(1).strip())
    m = re.search(r'class="[^"]*user_name[^"]*"[^>]*>([^<]{2,40})<', text)
    if m:
        out.setdefault("name", html.unescape(m.group(1).strip()))
    out["sub_hint"] = bool(re.search(r'(اشتراک|تمدید|پایان اشتراک|روز باقی)', text))
    return out


# --------------------------------------------------------------------------- #
# subscription check (uses one known play page)
# --------------------------------------------------------------------------- #
SUB_PROBE_PLAY = "488568"   # bezuidenhout-2025 (exists on the site)


def check_subscription() -> bool | None:
    if not STATE.get("logged_in"):
        return None
    cl = session_client()
    st, text, _ = cl.request(f"{SITE}/play/{SUB_PROBE_PLAY}/")
    if st != 200:
        with _lock:
            STATE["last_error"] = f"play probe http {st}"
            save_state()
        return None
    gated = "onlineplay_message" in text and not re.search(r'\.mp4|\.m3u8', text)
    has_files = bool(extract_play_files(text))
    sub = has_files and not gated
    with _lock:
        STATE["subscription"] = sub
        STATE["checked_at"] = time.time()
        save_state()
    return sub


# --------------------------------------------------------------------------- #
# play-page parsing
# --------------------------------------------------------------------------- #
def extract_play_files(page_html: str) -> list[dict]:
    """Parse the JS player literal on a play page into file entries."""
    out: list[dict] = []
    for m in re.finditer(r'file:\s*"(https?://[^"]+)"', page_html):
        url = m.group(1).replace("\\/", "/")
        tail = page_html[m.end(): m.end() + 900]
        def pick(key, default=""):
            mm = re.search(key + r':\s*"([^"]*)"', tail)
            return mm.group(1) if mm else default
        out.append({
            "file": url,
            "quality": pick("quality") or pick("label"),
            "fa_vtt": pick("fa_vtt"),
            "en_vtt": pick("en_vtt"),
            "dubled": pick("dubled").lower() == "true",
            "season": pick("season", "0"),
            "part": pick("part", "0"),
        })
    if out:
        return out
    for m in re.finditer(r'https?://[^"\'\s<>]+?\.(?:mp4|m3u8)[^"\'\s<>]*', page_html):
        out.append({"file": m.group(0), "quality": "", "fa_vtt": "", "en_vtt": "",
                    "dubled": False, "season": "0", "part": "0"})
    return out


def _json_slice(text: str, start: int) -> str:
    """Return the balanced [...] / {...} block starting at text[start]."""
    open_ch = text[start]
    close_ch = "]" if open_ch == "[" else "}"
    depth, i, in_str, esc = 0, start, False, False
    while i < len(text):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start: i + 1]
        i += 1
    return ""


def extract_series_files(page_html: str, season: int, ep: int) -> list[dict]:
    """Parse the seasons structure of a series play page for one episode."""
    i = page_html.find("seasons:")
    if i < 0:
        i = page_html.find('"seasons"')
    if i < 0:
        return []
    j = page_html.find("[", i)
    if j < 0:
        return []
    blob = _json_slice(page_html, j)
    if not blob:
        return []
    try:
        seasons = json.loads(blob)
    except Exception:
        return []
    try:
        eps = seasons[season - 1]
        files = eps[ep - 1]
        if isinstance(files, dict):
            files = [files]
    except Exception:
        return []
    out = []
    for f in files or []:
        if not isinstance(f, dict):
            continue
        url = f.get("file") or f.get("url")
        if not url:
            continue
        out.append({"file": url, "quality": str(f.get("quality") or f.get("label") or ""),
                    "fa_vtt": f.get("fa_vtt") or "", "en_vtt": f.get("en_vtt") or "",
                    "dubled": str(f.get("dubled", "")).lower() == "true",
                    "season": str(season), "part": str(ep)})
    return out


def find_play_ids(post_html: str) -> list[dict]:
    """Play links inside a movie/series page: [{'id': '488568', 'label': '...'}]."""
    out: list[dict] = []
    seen = set()
    for m in re.finditer(r'href="https://zarfilm\.com/play/(\d+)/?"', post_html):
        pid = m.group(1)
        if pid in seen:
            continue
        seen.add(pid)
        window = post_html[max(0, m.start() - 500): m.start() + 500]
        label = ""
        lm = re.search(r'>([^<>]{3,40})</(?:span|a|button|h\d)>', window)
        if lm:
            label = html.unescape(lm.group(1).strip())
        out.append({"id": pid, "label": label})
    return out


# --------------------------------------------------------------------------- #
# search + matching
# --------------------------------------------------------------------------- #
DROP_SLUGS = {"all-movie", "app", "cast", "contactus", "dmca", "faq", "lists", "members",
              "pricing", "series", "suggested", "term", "top-movie", "top-series", "account",
              "genre", "tag", "category", "play", "wp-content", "wp-admin", "page"}


def search_site(query: str) -> list[dict]:
    cl = session_client()
    q = urllib.parse.quote(query)
    st, text, _ = cl.request(f"{SITE}/?s={q}")
    if st != 200:
        return []
    results: list[dict] = []
    for block in re.findall(r'<article class="zf-media-card.*?</article>', text, re.S):
        href = re.search(r'href="(https://zarfilm\.com/(?:series/)?[^"]+?)"', block)
        if not href:
            continue
        url = href.group(1)
        slug = url.rstrip("/").split("/")[-1]
        if slug in DROP_SLUGS or "/dashboard/" in url or "/genre/" in url:
            continue
        tt = re.search(r'tt(\d{5,9})', block)
        alt = re.search(r'alt="([^"]*)"', block)
        results.append({"slug": slug, "url": url,
                        "tt": ("tt" + tt.group(1)) if tt else "",
                        "title": html.unescape(alt.group(1)) if alt else "",
                        "is_series": "/series/" in url})
    return results


def cinemeta(type_: str, id_: str) -> dict:
    base = id_.split(":")[0]
    url = f"https://v3-cinemeta.strem.io/meta/{type_}/{base}.json"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        return data.get("meta") or {}
    except Exception:
        return {}


def norm(s: str) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', (s or "").lower()).strip()


def pick_match(results: list[dict], tt: str, names: list[str], year: str,
               want_series: bool = False) -> dict | None:
    if not results:
        return None
    pool = [r for r in results if r.get("is_series") == want_series] or results
    if tt:
        for r in pool:
            if r.get("tt") == tt:
                return r
    for want in (True, False):
        for r in pool:
            title = norm(r.get("title", "")) or norm(r["slug"].replace("-", " "))
            for n in names:
                nn = norm(n)
                if not nn:
                    continue
                if (nn == title) if want else (nn and nn.replace(" ", "-") in r["slug"]):
                    return r
    if year:
        for r in pool:
            if year in r["slug"]:
                return r
    return pool[0]


# --------------------------------------------------------------------------- #
# stream building
# --------------------------------------------------------------------------- #
def build_streams(type_: str, id_: str) -> list[dict]:
    if not STATE.get("logged_in"):
        return []
    meta = cinemeta(type_, id_)
    names = [n for n in [meta.get("name", ""), meta.get("original_title", "")] if n]
    year = str(meta.get("releaseInfo", "") or "")[:4]
    tt = id_.split(":")[0]
    parts = id_.split(":")
    want_series = type_ == "series"
    want_season = int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None
    want_ep = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    if not names:
        return []

    cl = session_client()
    results: list[dict] = []
    for n in names[:2]:
        results = search_site(n)
        if results:
            break
    hit = pick_match(results, tt, names, year, want_series)
    if not hit:
        return []

    st, post_html, _ = cl.request(hit["url"])
    if st != 200:
        return []
    play_ids: list[dict] = []
    for m in re.finditer(r'/play/(\d+)', post_html):
        if not any(p["id"] == m.group(1) for p in play_ids):
            play_ids.append({"id": m.group(1), "label": ""})
    if not play_ids:
        return []

    streams: list[dict] = []
    seen: set[str] = set()
    for p in play_ids[:6]:
        st, page, _ = cl.request(f"{SITE}/play/{p['id']}/")
        if st != 200:
            continue
        files = []
        if want_series and want_season and want_ep:
            files = extract_series_files(page, want_season, want_ep)
        if not files:
            files = extract_play_files(page)
        for f in files:
            url = f["file"]
            if url in seen:
                continue
            seen.add(url)
            q = (f.get("quality") or "").strip()
            bits: list[str] = []
            if f.get("dubled"):
                bits.append("دوبله فارسی")
            elif f.get("fa_vtt"):
                bits.append("زیرنویس فارسی")
            if want_series and want_season:
                bits.append(f"فصل {want_season} قسمت {want_ep}")
            stream = {
                "name": (ADDON_NAME + (" · " + q + "p" if q else "")).strip(),
                "title": " • ".join(bits) or "پخش آنلاین",
                "url": url,
            }
            if f.get("fa_vtt"):
                stream["subtitles"] = [{"lang": "per", "url": f["fa_vtt"]}]
            streams.append(stream)
    streams.sort(key=lambda x: 0 if "1080" in x["name"] else 1 if "720" in x["name"] else 2)
    return streams


# --------------------------------------------------------------------------- #
# HTML (login / status page)
# --------------------------------------------------------------------------- #
CSS = """
:root{--bg:#0c0f13;--card:#141a21;--line:#222c37;--txt:#e8eef5;--mut:#8ea0b3;--acc:#e9830a;--ok:#20b26b;--bad:#e5484d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:Vazirmatn,Tahoma,system-ui,sans-serif;
 direction:rtl;line-height:1.7;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:28px 16px}
main{width:100%;max-width:430px}
h1{font-size:1.45rem;margin:0 0 4px;font-weight:700}
.sub{color:var(--mut);font-size:.9rem;margin:0 0 22px}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:22px}
label{display:block;font-size:.85rem;color:var(--mut);margin:14px 0 6px}
input[type=text],input[type=password]{width:100%;padding:11px 13px;border-radius:12px;border:1px solid var(--line);
 background:#0f141a;color:var(--txt);font:inherit;font-size:.95rem;outline:none}
input[type=text]:focus,input[type=password]:focus{border-color:var(--acc)}
.cap{display:flex;gap:10px;align-items:center}
.cap img{height:46px;border-radius:10px;background:#fff;padding:2px}
.cap input{flex:1;min-width:0}
.cap button{padding:10px 12px;font-size:1rem;line-height:1}
button{font:inherit;cursor:pointer;border:0;border-radius:12px}
.primary{width:100%;margin-top:20px;padding:12px;background:var(--acc);color:#12161b;font-weight:700;font-size:.95rem;
 transition:filter .18s cubic-bezier(.22,1,.36,1)}
.primary:hover{filter:brightness(1.08)}
.ghost{background:transparent;border:1px solid var(--line);color:var(--txt);padding:9px 14px;font-size:.88rem;
 transition:border-color .18s cubic-bezier(.22,1,.36,1)}
.ghost:hover{border-color:var(--acc)}
.msg{margin-top:16px;padding:10px 12px;border-radius:12px;font-size:.88rem}
.msg.err{background:#2a1416;color:#ffb3b5;border:1px solid #54222a}
.msg.ok{background:#0f2a1e;color:#a6f0c6;border:1px solid #1d4f38}
.row{display:flex;justify-content:space-between;gap:10px;padding:10px 0;border-bottom:1px solid var(--line);font-size:.9rem}
.row:last-of-type{border-bottom:0}
.row b{font-weight:600}
.actions{display:flex;gap:10px;margin-top:18px}
.badge{font-size:.82rem;padding:3px 10px;border-radius:999px}
.badge.ok{background:#0f2a1e;color:#a6f0c6}
.badge.bad{background:#2a1416;color:#ffb3b5}
.badge.unk{background:#1b232c;color:var(--mut)}
a{color:var(--acc)}
.install{display:block;text-align:center;margin-top:16px;padding:11px;border-radius:12px;background:#0f141a;
 border:1px dashed var(--line);color:var(--txt);text-decoration:none;font-size:.88rem}
.install:hover{border-color:var(--acc)}
code{direction:ltr;display:inline-block;font-size:.8rem;color:var(--mut)}
footer{margin-top:16px;text-align:center;color:var(--mut);font-size:.78rem}
"""


def page_wrap(body: str) -> str:
    return f"""<!doctype html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>زارفیلم برای Stremio</title>
<style>{CSS}</style></head><body><main>{body}</main></body></html>"""


def render_login(error: str = "") -> str:
    try:
        info = start_login()
        ctx = info["ctx"]
        captcha_html = (f'<div class="cap"><img src="/captcha?ctx={ctx}" alt="کد امنیتی" width="120" height="46">'
                        f'<input type="text" name="captcha" inputmode="numeric" autocomplete="off" required placeholder="عدد تصویر">'
                        f'<button type="button" class="ghost" onclick="reload()" title="تصویر تازه">↻</button></div>')
    except Exception as exc:
        ctx = ""
        captcha_html = f'<div class="msg err">دریافت کد امنیتی ناموفق بود: {html.escape(str(exc))}</div>'
    err = f'<div class="msg err">{html.escape(error)}</div>' if error else ""
    body = f"""<h1>زارفیلم برای Stremio</h1>
<p class="sub">با حساب زرفیلم وارد شو تا پخش‌آنلاین به‌عنوان سورس داخل Stremio بیاید.</p>
<div class="card">
 <form method="post" action="/login">
  <input type="hidden" name="ctx" value="{ctx}">
  <label>ایمیل، موبایل یا نام کاربری</label>
  <input type="text" name="username" autocomplete="username" required>
  <label>رمز عبور</label>
  <input type="password" name="password" autocomplete="current-password" required>
  <label>کد امنیتی</label>
  {captcha_html}
  <button class="primary" type="submit">ورود به زرفیلم</button>
 </form>
 {err}
</div>
<footer>اطلاعات ورود فقط روی همین کامپیوتر در پوشه‌ی افزونه ذخیره می‌شود.</footer>
<script>function reload(){{location.href='/';}}</script>"""
    return page_wrap(body)


def render_status(msg: str = "", ok: bool = False) -> str:
    sub = STATE.get("subscription")
    badge = ('<span class="badge ok">فعال</span>' if sub else
             '<span class="badge bad">غیرفعال</span>' if sub is False else
             '<span class="badge unk">نامشخص</span>')
    when = time.strftime("%H:%M", time.localtime(STATE.get("checked_at") or 0)) if STATE.get("checked_at") else "-"
    alert = ""
    if msg:
        alert = f'<div class="msg {"ok" if ok else "err"}">{html.escape(msg)}</div>'
    manifest = f"http://127.0.0.1:{PORT}/manifest.json"
    body = f"""<h1>زارفیلم برای Stremio</h1>
<p class="sub">حساب وصل است. حالا addon را در Stremio نصب کن.</p>
<div class="card">
 <div class="row"><span>کاربر</span><b>{html.escape(STATE.get('display_name') or STATE.get('username') or '-')}</b></div>
 <div class="row"><span>اشتراک پخش آنلاین</span>{badge}</div>
 <div class="row"><span>آخرین بررسی</span><b>{when}</b></div>
 <a class="install" href="stremio://{manifest.replace('http://','')}">نصب در Stremio</a>
 <div class="row" style="border:0;padding-top:14px"><span>آدرس دستی</span><code>{manifest}</code></div>
 <div class="actions">
  <form method="post" action="/refresh" style="flex:1"><button class="ghost" style="width:100%" type="submit">بررسی دوباره اشتراک</button></form>
  <form method="post" action="/logout" style="flex:1"><button class="ghost" style="width:100%" type="submit">خروج</button></form>
 </div>
 {alert}
</div>
<footer>این صفحه محلی است و فقط روی 127.0.0.1 گوش می‌دهد.</footer>"""
    return page_wrap(body)


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "ZarfilmAddon/0.1"

    def log_message(self, fmt, *args):  # quieter logs
        sys.stderr.write("[zf] %s - %s\n" % (self.address_string(), fmt % args))

    def _log(self):
        try:
            with open(DATA_DIR / "requests.log", "a", encoding="utf-8") as fh:
                fh.write("%s %s %s\n" % (time.strftime("%H:%M:%S"), self.path,
                                          (self.headers.get("User-Agent") or "")[:40]))
        except Exception:
            pass

    # -- helpers ---------------------------------------------------------- #
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code, text):
        self._send(code, text, "text/html; charset=utf-8")

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _form(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

    # -- routes ----------------------------------------------------------- #
    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def do_GET(self):
        self._log()
        u = urllib.parse.urlparse(self.path)
        path = u.path
        qs = urllib.parse.parse_qs(u.query)
        if path in ("/", "/index.html"):
            return self._html(200, render_status() if STATE.get("logged_in") else render_login())
        if path == "/captcha":
            ctx = (qs.get("ctx") or [""])[0]
            with _lock:
                p = _pending.get(ctx)
            if not p:
                return self._send(404, b"no captcha", "text/plain")
            return self._send(200, p["img"], p.get("ctype") or "image/png")
        if path == "/manifest.json":
            return self._json(200, manifest())
        if path.startswith("/stream/") and path.endswith(".json"):
            parts = path.strip("/").split("/")
            if len(parts) == 3:
                _, type_, id_ = parts
                id_ = id_[:-5]
                try:
                    streams = build_streams(type_, id_)
                except Exception as exc:
                    sys.stderr.write(f"[zf] stream error {id_}: {exc}\n")
                    streams = []
                return self._json(200, {"streams": streams})
        if path == "/health":
            return self._json(200, {"ok": True, "logged_in": bool(STATE.get("logged_in")),
                                    "subscription": STATE.get("subscription")})
        if path == "/debug":
            target = (qs.get("path") or ["/"])[0]
            cl = session_client()
            st, text, ctype = cl.request(SITE + target)
            return self._json(200, {"status": st, "len": len(text), "head": text[:8000]})
        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        self._log()
        path = urllib.parse.urlparse(self.path).path
        if path == "/login":
            f = self._form()
            try:
                res = finish_login(f.get("ctx", ""), f.get("username", ""),
                                   f.get("password", ""), f.get("captcha", ""))
            except Exception as exc:
                res = {"ok": False, "message": f"خطای غیرمنتظره: {exc}"}
            if res["ok"]:
                return self._html(200, render_status(res["message"], ok=True))
            return self._html(200, render_login(res["message"]))
        if path == "/logout":
            logout()
            return self._html(200, render_login("از حساب خارج شدی."))
        if path == "/refresh":
            sub = check_subscription()
            text = "اشتراک فعال است." if sub else "اشتراک فعال دیده نشد."
            return self._html(200, render_status(text, ok=bool(sub)))
        return self._send(404, b"not found", "text/plain")


def manifest() -> dict:
    return {
        "id": ADDON_ID,
        "version": ADDON_VERSION,
        "name": ADDON_NAME,
        "description": "پخش آنلاین از حساب زرفیلم (اشتراک شخصی)",
        "logo": "https://zarfilm.com/wp-content/uploads/2023/08/new-logo-zarfilm.png",
        "resources": ["stream"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {"configurable": False},
    }


def main():
    load_state()
    if "--check" in sys.argv:
        print(json.dumps({k: v for k, v in STATE.items() if k != "cookies"}, ensure_ascii=False), flush=True)
        return
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"[zf] zarfilm addon on http://127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
