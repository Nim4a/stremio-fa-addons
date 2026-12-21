# Stremio Persian Addons

Two small, dependency-free local addons for [Stremio](https://www.stremio.com/) that bring Persian streaming sources into the stream list.

Both are single-file Python servers (stdlib only, Python 3.10+) that listen on `127.0.0.1` and are added to Stremio as normal HTTP addons.

| Addon | Port | Login | What it does |
|---|---|---|---|
| **zarfilm-addon** | 7099 | yes, inside the addon page | Streams from your zarfilm.com account (movies + series, dubbing / Persian subtitles, external `.vtt` subtitles) |
| **free-source-addon** | 7100 | no | Free movie/series sources from the DarkNama / CCloud backend (same catalogue API), proxied so Range requests work over plain HTTP CDN hosts |

---

## زارفـیلم (`zarfilm-addon`)

1. `python zarfilm-addon/addon.py`
2. Open <http://127.0.0.1:7099/> and log in with your own account (username + password + captcha image).
   The session is stored only in `zarfilm-addon/data/session.json` on your machine.
3. In Stremio → Addons → install `http://127.0.0.1:7099/manifest.json` (or click the install button on the page).

Notes

* The site allows one web session per account. The addon logs in with the app user-agent and, when the site asks which device to keep, automatically kicks the old web session.
* Streams are direct MP4 links from the site; the Persian subtitle track is passed to Stremio as an external subtitle.
* Endpoints: `/`, `/captcha`, `/manifest.json`, `/stream/{type}/{id}.json`, `/health`.

## سورس آزاد (`free-source-addon`)

1. `python free-source-addon/addon.py`
2. In Stremio install `http://127.0.0.1:7100/manifest.json` (or click the install button on <http://127.0.0.1:7100/>).

Notes

* No account is needed. Titles are matched through Cinemeta (IMDb id → title/year) and looked up in the catalogue API.
* Media files live on plain-HTTP CDN hosts whose DNS is often hijacked/fake on VPN TUNs. The addon resolves the real IP over DNS-over-HTTPS, sends the correct `Host` header and proxies the stream (Range-aware) on `/v?u=...`.
* Persian subtitles that are burned in are shown as «زیرنویس فارسی», dubbed versions as «دوبله فارسی».
* Endpoints: `/`, `/manifest.json`, `/stream/{type}/{id}.json`, `/v?u=...`, `/health`.

## سورس وب (`web-source-addon`)

1. `python web-source-addon/addon.py`
2. In Stremio install `http://127.0.0.1:7101/manifest.json`.

Notes

* Needs the TMDB id, which Cinemeta provides as `moviedb_id`; series use the episode id `tt…:S:E`.
* Playlists are rewritten on `/play` and segments relayed on `/seg` (content type sniffed: TS → `video/mp2t`, MP4 → `video/mp4`) — the upstream CDNs name TS segments `.jpg` / `.png`.
* Providers seen: Astra (`stream-library`), Kumo (`uwu`), Orion (`moviebox`), Vega (`vidy`).

---

## Windows: start hidden at login

```powershell
.\install-startup.ps1
```

Creates a small `.vbs` launcher in your Startup folder that starts both addons without a console window (uses `pythonw`). Remove the files from `shell:startup` to undo.

## Run as a service / elsewhere

Both scripts read their port from the environment (`ZF_PORT`, `DN_PORT`) and keep all state in a `data/` folder next to the script, so they can be moved or run from any directory.

## Disclaimer

Unofficial, personal-use tools. They do not host any content; they only talk to services you already use from your own machine and your own account.
