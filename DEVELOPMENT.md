<div align="center">

<img src="assets/banner.svg" alt="myc3l1um: the hidden network beneath your media library" width="800"/>

<p>
  <a href="https://github.com/corveck79/mycelium/releases"><img src="https://img.shields.io/github/v/release/corveck79/mycelium?include_prereleases&color=22d3ee" alt="Release"/></a>
  <a href="https://hub.docker.com/r/corveck/mycelium"><img src="https://img.shields.io/docker/pulls/corveck/mycelium?color=2496ED&logo=docker&logoColor=white" alt="Docker Pulls"/></a>
  <a href="https://github.com/corveck79/mycelium/pkgs/container/mycelium"><img src="https://img.shields.io/badge/ghcr.io-mycelium-2496ED.svg?logo=docker&logoColor=white" alt="GHCR"/></a>
  <img src="https://img.shields.io/badge/python-3.12-blue.svg" alt="Python 3.12"/>
  <img src="https://img.shields.io/badge/license-MIT-22d3ee.svg" alt="MIT licensed"/>
</p>

<h3>The hidden network beneath your media library.</h3>

<p>
  One container that turns watchlist clicks into Jellyfin-ready streams via
  <a href="https://torbox.app">TorBox</a> or <a href="https://real-debrid.com">RealDebrid</a> -
  typically under 30 seconds for cached releases, with no permanent media library stored locally.<br>
  Inspired by <a href="https://docs.elfhosted.com/app/catbox/">elfhosted CatBox</a>:
  torrents are added on-demand at playback, released after idle time.
  Your library can be as large as you want.<br>
  Also includes <strong>Mycelium Spore</strong>  -  a custom-built Plex integration that streams
  directly from TorBox CDN without rclone, FUSE, or local storage. <em>(experimental)</em>
</p>

<p>
  <a href="#-quick-start">Quick start</a> ·
  <a href="#-features">Features</a> ·
  <a href="#-mycelium-spore-experimental--work-in-progress">Spore</a> ·
  <a href="#-full-vs-lite">Full vs Lite</a> ·
  <a href="#-architecture">Architecture</a> ·
  <a href="#%EF%B8%8F-configuration">Configuration</a> ·
  <a href="#-faq">FAQ</a>
</p>

</div>

---

<p align="center">
  <img src="assets/screenshot-discover.png.png" alt="Mycelium Discover UI" width="900"/>
</p>

> [!NOTE]
> **Beta.** Mycelium is in active use and works reliably, but it's still evolving.
> Primarily tested on Synology NAS + Jellyfin + TorBox. The setup wizard handles
> initial configuration - no `.env` editing required.
> [Open an issue](https://github.com/corveck79/mycelium/issues) if something breaks.

---

## 🍄 What is Mycelium?

Browse TMDB, click **+ Add**, and within seconds a `.strm` file lands in your Jellyfin library
that streams directly from TorBox or RealDebrid. No FUSE, no rclone, no local downloads.

```
  Built-in Discover UI   OR   Seerr / Jellyseerr webhook
              |                          |
  Zilean + Torrentio  ->  cache-check TorBox / RealDebrid  ->  best release
                                    |
                    .strm files with Catbox proxy URLs
                                    |
          Jellyfin plays  ->  /stream/<token>  ->  CDN (on-demand)
```

**Two UIs, one container:**

| | Path | Purpose |
|--|--|--|
| **SPA** | `/` | Discover, Library, Watchlist, multi-user request management |
| **Admin** | `/admin` | Two tabs: **Dashboard** (users, Radarr/Sonarr import, Auto-approve, genre tabs, maintenance) and **Classic** (overview, blacklist, repair, settings, logs) |

The Dashboard maintenance panel reads `/ui/api/maintenance` (admin only). It
shows the actual in-process repair schedule, next run, last successful run and
latest counters. Canonical migration, duplicate-file cleanup and TorBox import
remain manual; the existing six-hour Catbox repair job shares tracking with its
manual button. This does not add schedules or run maintenance on page load.

`maintenance_runs` stores manual/scheduled starts and outcomes in the existing
SQLite database. History begins when this version is installed; it is not
reconstructed from logs. Only allowlisted integer counters and fixed reason
codes are saved, never exception text, URLs or tokens. Busy/missing-library
deferrals, reported item errors and exceptions do not advance last success.
The single app/scheduler worker marks unfinished runs as completion unknown
after restart, without retrying them. Keep the existing one-worker deployment
contract. History retains the latest 100 rows per action plus its last success.
Completion means the pass returned without reported errors; skipped entries and
requeued processing remain visible and are not a playback guarantee. General
daily cleanup is a separate task and is not credited as running these buttons.

**Works with:**

| Media server | Notes |
|---|---|
| **Jellyfin** | Primary target, fully tested |
| **Emby** | `.strm` support built-in |
| **Kodi** | Add the `.strm` folder as a source |
| **Plex** | Via optional WebDAV (see FAQ) |
| **Infuse** | Via WebDAV |

---

## 🌿 Full vs Lite

One image, two profiles. Choose in the setup wizard or toggle via Settings (restart required).

| Feature | Full | Lite |
|---|:---:|:---:|
| **Always active** | | |
| Webhook handler (Seerr / Jellyseerr) | ✅ | ✅ |
| Processor (torrent search + TorBox) | ✅ | ✅ |
| STRM generator + Catbox | ✅ | ✅ |
| Retry queue + DB backup + watchdogs | ✅ | ✅ |
| Admin dashboard (`/admin`) | ✅ | ✅ |
| **Full only** | | |
| React SPA (Discover, Library, Watchlist) | ✅ | ❌ |
| Web Player (browser streaming) | ✅ | ❌ |
| Trakt scrobbling + auto-request | ✅ | ❌ |
| MDBList integration | ✅ | ❌ |
| Auto-approve (genre rules + favorite actors) | ✅ | ❌ |
| Auto-upgrade + season-pack consolidation | ✅ | ❌ |
| Trending / auto-add | ✅ | ❌ |
| **Resources (idle)** | ~290 MB / ~1% CPU | ~140 MB / ~0% CPU |

---

## 🌱 Why Mycelium?

The existing debrid-to-media-server toolchain kept breaking: RealDebrid purged content without warning, FUSE mounts don't survive Synology's kernel, and strm-based alternatives wiped libraries on restart with no way to diagnose why. Mycelium replaces the Sonarr/Radarr/Prowlarr/Bazarr/Seerr/rclone/FUSE stack with a single container.

> *Mycelium is the network of fungal threads beneath every forest. It connects the trees and keeps them alive. The mushroom is the only part you see.*

---

## ✨ Features

<details open>
<summary><b>Core pipeline</b></summary>

- **Two request paths**: built-in TMDB browser OR Seerr/Jellyseerr webhook
- **Zilean + Torrentio + MediaFusion** parallel cache discovery, with plain
  Torrentio fallback when a configured endpoint omits torrent hashes
- **Prowlarr torrent + Usenet fallback** when fast cache sources miss
- **TorBox + RealDebrid** cache-first strategy with 429 retry and per-hash blacklist
- **Age-aware episode monitoring** retries recent misses hourly while reserving
  part of every batch for older backlog
- **Jellyfin-friendly naming**: `Movie (Year)/Movie (Year).strm`, `Series/Season XX/S01E01.strm`
- **Automatic library refresh** after every add

</details>

<details open>
<summary><b>Catbox lazy materialization (recommended)</b></summary>

Each `.strm` contains a proxy URL (`/stream/<token>`) instead of a direct CDN link. Mycelium pre-warms the torrent in TorBox at add-time so first play is instant. For series, each episode play triggers a background preload of the next (waterfall). The torrent is released after idle time. Library size is effectively unlimited.

```mermaid
sequenceDiagram
    autonumber
    Jellyfin->>Mycelium: GET /stream/<token>
    Mycelium->>TorBox: torrent in mylist?
    alt released
        Mycelium->>TorBox: re-add magnet
        TorBox-->>Mycelium: ready (cached)
    end
    Mycelium->>TorBox: signed CDN URL
    Mycelium-->>Jellyfin: 307 redirect
    Jellyfin->>TorBox: stream from CDN
```

</details>

<details>
<summary><b>Discover + Library SPA</b></summary>

- Poster grids: trending, popular, top rated, now playing, upcoming
- Per-service filtering: Netflix, Prime, Disney+, HBO Max, Apple TV+, and more
- Admin-configurable **genre tabs**: extra Discover rows per genre, optionally bounded by a year range
- Per-user **language filter**: include/exclude content by original language
- Real search bar in the topbar, live multi-search across movies and series
- Detail modals with cast, trailers, seasons, where-to-stream badges, recommendations
- **Clickable cast**: click an actor to see bio + filmography, with a Follow button (see Auto-approve)
- Library view with movies and per-episode series status; click-to-open-in-Jellyfin toggle in Settings
- Watchlist per user, multi-user with admin approval flow

</details>

<details>
<summary><b>Smart picks</b></summary>

- **Audio language preference**: boosts releases matching your language(s)
- **Auto-upgrade**: replaces 720p with cached 1080p or 2160p when available
- **Season-pack consolidation**: swaps per-episode torrents for one cached pack
- **Trending pre-cache**: TMDB top-N auto-adds if already cached on TorBox
- **Radarr / Sonarr bulk import**: pull your entire monitored library in one click
- **Fake-quality filter**: rejects cams/trailers mislabeled as high resolution using a file-size-vs-runtime plausibility check
- **Unreleased-title guard**: blocks pre-release titles that would otherwise pull in fake/cam "cached" releases

</details>

<details>
<summary><b>Auto-approve</b></summary>

Admin-configurable automatic requesting, on top of the manual SPA/webhook paths.

- **Genre rules**: pick a genre + optional year range (e.g. Action movies 2015-2024); enabled rules fill into one shared daily budget
- **Favorite actors**: any user can follow an actor from their detail page; a separate daily budget auto-requests new titles from their filmography, skipping talk shows/news/reality TV
- Both reuse the normal request pipeline, so quality filtering, release-date guards, and dedup against your library all apply exactly as they do for manual requests
- Configurable in Admin > Dashboard

</details>

<details>
<summary><b>Robustness</b></summary>

- SQLite WAL mode + integrity check on startup, weekly VACUUM
- Per-IMDB mutex prevents double-processing
- Failed-hash blacklist after N retries, smart retry backoff (60m / 6h / 24h)
- Self-healing strm probe and cleanup task
- Watchdog: deadman switch and disk-space alerts
- Daily DB backup (14 retained), recovery wizard, library import after disaster
- **TorBox library scan** (Admin > Dashboard > Maintenance): backfills `.strm` files for anything already cached in TorBox that Mycelium has no record of, e.g. after a DB reset

</details>

<details>
<summary><b>Web Player</b></summary>

Stream directly in the browser - no Jellyfin client needed.

- Works in Chrome, Firefox, Safari, Edge, Android
- Remux-only: video always copied, zero NAS CPU
- HEVC as fMP4 HLS, H.264 as mpegts
- Multi-audio language switching, OpenSubtitles fallback
- HDR automatically filtered, falls back to best SDR candidate
- Per-user opt-in via Admin > Users

</details>

<details>
<summary><b>Trakt</b></summary>

- Watched badges on posters in Discover and Library
- Automatic scrobble on playback via Web Player
- **Auto-request from watchlist**: new watchlist items are queued for download (not just synced into the browsing watchlist), capped daily
- Connect via Settings > Trakt (OAuth device flow, no redirect URI needed)

</details>

<details>
<summary><b>MDBList</b></summary>

- Connect your own [MDBList](https://mdblist.com) API key (no OAuth, just a key from your account preferences)
- Pick which of your lists to sync
- **Auto-request from list**: new items are queued for download, capped daily
- Connect via Settings > MDBList

</details>

---

## 🍄 Mycelium Spore *(experimental  -  work in progress)*

**Mycelium Spore** is a custom-built Plex integration developed specifically for Mycelium. Unlike solutions that require rclone, FUSE mounts, or virtual filesystems, Spore works through a lightweight transcoder wrapper with no kernel modules or permanent local media library. An optional bounded SSD block cache can protect concurrent playback.

Plex streams directly from TorBox CDN on demand.

```
Plex scans stub .mkv files  →  user presses Play
  →  Plex Transcoder called with -i /plex-media/movie.mkv
  →  plex_transcoder_wrapper.sh rewrites -i to http://mycelium/spore-stream/<token>
  →  FFmpeg reads real video directly from TorBox CDN
  →  Plex serves stream to client
```

**How it works:**
- Mycelium writes a small stub `.mkv` per item into a Plex-scanned folder  -  no real video data, just enough metadata for Plex to display the library
- A transcoder wrapper intercepts every playback request and replaces the stub path with a live CDN stream URL
- On first play, Mycelium builds a fast-start header and can retain bounded demand-only SSD blocks
- Concurrent viewers of the same title share one TorBox fetch per block, reducing Watch Together rate limits
- Audio and subtitle tracks are automatically updated in the stub after first play

**Setup** (Docker Compose):

```yaml
environment:
  - SPORE_ENABLED=true
  - SPORE_MEDIA_PATH=/data/plex-media   # path Plex scans
  - SPORE_READ_CACHE_ENABLED=true       # optional shared playback blocks
  - SPORE_READ_CACHE_BUDGET_GB=100
volumes:
  - ./data/plex-media:/plex-media:ro    # mount into Plex container (read-only)
  - ./spore:/spore                       # wrapper script
  - ./spore-cache:/mnt/spore-cache       # optional bounded playback cache
```

### Progression enrichment

Plex marker and preview generation needs real media bytes, not the small Spore
stub. Optional progression enrichment stages a bounded local copy only while
Plex is idle, runs native targeted analysis, and then restores the exact stub.
Mycelium polls Plex's real session endpoint and resolves the exact playing Part
path back to a virtual item. Spore reads, NFS probes, preflight requests, and
Catbox materialization do not enqueue work. A movie queues only itself. An
episode queues at most 12 episodes from its current season, biased from the
played episode forward, plus the first two episodes of the next populated
season.

The worker matches the Plex library item by IMDb first, then TMDB. It uses a
normalized title and year only when that pair identifies exactly one candidate.
Every batch is claimed atomically with a renewable lease, increments attempts
at claim time, retries with bounded exponential backoff, and dead-letters after
five failed claims. A delayed or poisoned title therefore cannot block the rest
of the queue. Movies and series both use the same full-media analysis path.

```yaml
environment:
  - ENRICHMENT_ENABLED=true
  - ENRICHMENT_SESSION_POLL_SECONDS=15
  - ENRICHMENT_SEASON_CAP=12
  - ENRICHMENT_NEXT_SEASON_EPISODES=2
  - ENRICHMENT_CACHE_DIR=/mnt/spore-cache/analysis
  - ENRICHMENT_MAX_BATCH_GB=160
  - ENRICHMENT_MIN_FREE_GB=25
  - ENRICHMENT_LEASE_SECONDS=28800
  - ENRICHMENT_MAX_ATTEMPTS=5
  - ENRICHMENT_RETRY_BASE_SECONDS=900
volumes:
  # Mount the same absolute path into both Mycelium (read-write) and Plex
  # (read-only), because the temporary stub symlink uses this exact path.
  - ./spore-cache/analysis:/mnt/spore-cache/analysis
```

The Plex container also needs the analysis directory mounted read-only. Set
`PLEX_URL` and `PLEX_TOKEN` in Mycelium, keep Plex Butler deep-analysis tasks
disabled, and never use the Plex `asap` analysis mode with a virtual library.
Mycelium verifies all four analysis behavior preferences are `never` during
startup and after every batch. It remains fail-closed when that read-back does
not match. The byte cap is enforced against bytes actually streamed, even when
the CDN omits or misstates `Content-Length`. A queue row is completed only after
an observed analysis activity lifecycle or changed media metadata, successful
stub checksum restoration, and a verified return to the safe preferences.

Before replacing an older, untrusted pending backlog, inspect it and make a
recoverable SQLite backup plus quarantine. Completed rows are never changed.
Quarantined staged media is moved aside, not deleted, and a later confirmed Plex
session safely requeues only its bounded window.

```bash
python3 /app/scripts/rebuild_enrichment_queue.py status
python3 /app/scripts/rebuild_enrichment_queue.py quarantine QUARANTINE_PENDING
python3 /app/scripts/rebuild_enrichment_queue.py restore BATCH_ID RESTORE_QUARANTINE
```

### Durable targeted Plex scan spool

Targeted Plex scans default to the legacy two-column queue for compatibility.
After the host consumer supports the versioned contract, enable the durable
spool. Legacy mode still holds `analyze` operations in this spool so they are
not discarded while the consumer upgrade is pending:

```yaml
environment:
  - PLEX_SCAN_QUEUE_MODE=spool
  - PLEX_SCAN_SPOOL_DIR=/data/plex-scan-spool
```

The standard `./data:/data` mount already places the spool at
`./data/plex-scan-spool` on the host, so it does not require another Mycelium
volume. Point the host consumer at that same host directory.

The spool contains `ready`, `working`, `done`, `dead`, and `temp` directories.
Each JSON v1 request retains `mode` (`scan`, `remove`, or `analyze`), `section`
as a numeric string, `path`, a deterministic request ID, claim attempts, retry
time, lease owner and expiry, and the last error. Producers deduplicate pending
requests. Consumers must hold `.queue.lock` for each state transition,
increment attempts at claim, renew long leases, archive successes in `done`,
and retain exhausted or invalid requests in `dead`. An `analyze` request is
never degraded to the Plex refresh API.

In your Plex container, add an entrypoint that installs the wrapper once:

```yaml
entrypoint:
  - /bin/sh
  - -c
  - |
    if [ ! -f '/usr/lib/plexmediaserver/Plex Transcoder.real' ]; then
      mv '/usr/lib/plexmediaserver/Plex Transcoder' '/usr/lib/plexmediaserver/Plex Transcoder.real'
    fi
    cp /spore/plex_transcoder_wrapper.sh '/usr/lib/plexmediaserver/Plex Transcoder'
    chmod +x '/usr/lib/plexmediaserver/Plex Transcoder'
    exec /init
```

> **Status:** Confirmed working on Android (Plex app) and Linux desktop. Shield TV testing in progress. Dolby Vision and lossless audio passthrough are not supported  -  Plex always transcodes via the wrapper.

---

## 🚀 Quick start

**Prerequisites:**
- Docker + Docker Compose
- A [TorBox](https://torbox.app) account (Essential plan or higher recommended)
- [Jellyfin](https://jellyfin.org) running

```bash
docker run -d \
  -p 8088:8088 \
  -v ./data:/data \
  --name mycelium \
  corveck/mycelium:latest
```

Or with Docker Compose:

```bash
git clone https://github.com/corveck79/mycelium.git
cd mycelium
docker compose up -d
```

Open **`http://<your-host>:8088`** - the setup wizard walks you through everything. Each step has a **Test** button. The first account you create becomes admin.

**Optional add-ons** (not needed to get started):
- [Zilean](https://github.com/iPromKnight/zilean) - self-hosted hash index, faster and private. Two modes: **external**
  (point at your own Zilean + Postgres service via `ZILEAN_URL`) or **native** (`ZILEAN_MODE=native`, built directly
  into Mycelium - no separate container, syncs the DMM hashlist into a local SQLite index). Switching from external to
  native doesn't mean starting over: the Settings tab has a one-time Postgres import that pulls your existing hashes
  straight from your external Zilean's database.
- [RealDebrid](https://real-debrid.com) - fallback debrid when TorBox misses
- [Jellyseerr](https://jellyseerr.dev) / [Overseerr](https://overseerr.dev) - request portal via webhook
- [OpenSubtitles](https://www.opensubtitles.com/en/consumers) - auto subtitle download
- [Trakt](https://trakt.tv) - watched badges, scrobbling, watchlist auto-request
- [MDBList](https://mdblist.com) - list sync + auto-request

---

## 📖 Community guides

- **[Proxmox / NAS install guide](docs/install-guide.html)** - step-by-step for Proxmox LXC and Synology NAS.
  Written by [Ventrex](https://github.com/Ventrex07).

---

## 🏗 Architecture

```mermaid
flowchart LR
    User[👤 User in SPA] -->|+ Add| Mycelium
    Seerr -.->|optional webhook| Mycelium
    Radarr -.->|bulk import| Mycelium
    Sonarr -.->|bulk import| Mycelium
    Mycelium -->|search| Zilean & Torrentio
    Mycelium -->|cache-check + add| TorBox
    Mycelium -->|TMDB lookup| TMDB
    Mycelium -->|writes| strm[.strm files]
    strm --> Jellyfin
    Jellyfin -->|press play| Mycelium
    Mycelium -->|307 redirect| CDN[TorBox CDN]
```

| Component | Role |
|---|---|
| `processor.py` | Request, search, cache check, add to TorBox |
| `catbox.py` | Lazy materialize / release lifecycle |
| `strm_generator.py` | Writes `.strm` files |
| `monitor.py` | New-episode tracking for monitored series |
| `upgrader.py` | Auto-upgrade quality + season-pack consolidation |
| `cleanup.py` | Repair broken strms, merge duplicates |
| `arr_import.py` | Radarr / Sonarr bulk import |
| `auto_approve.py` | Genre-rule fill + favorite-actor auto-request |
| `mdblist.py` | MDBList list sync + auto-request |
| `plugins/trakt/` | Trakt OAuth, watchlist sync, watched status, scrobble, auto-request |
| `webdav.py` | Optional WebDAV server for Plex/Emby |
| `app.py` | Flask app, scheduler, all routes |

---

## 🔒 Security

- All UI and API routes require login. CSRF protection on all forms.
- **Webhook secret** auto-generated on first start, shown in Admin > Integration Endpoints. In Seerr/Jellyseerr, paste it into the webhook agent's **Authorization Header** field, which is sent as the `Authorization` header (the raw secret or `Bearer <secret>` both work). Other callers can use the `X-Webhook-Secret` header. Query-string credentials are rejected because URLs are commonly retained in access logs. Override the secret with `WEBHOOK_SECRET` in `.env`.
- `/setup` locked after first run - admin only via Settings > Re-run wizard.
- `/metrics` requires admin session or `X-Metrics-Token` header (`METRICS_TOKEN` in `.env`).
- `/health/discord/v1/*` requires `Authorization: Bearer <MYCELIUM_BOT_TOKEN>` and returns only sanitized, read-only operational data.
- WebDAV (`/dav`) uses HTTP Basic Auth against the Mycelium user database.

---

## ⚙️ Configuration

Most settings are hot-reloadable via the Settings tab. Only scheduler intervals require a restart.

Full reference: [`.env.example`](.env.example). Key variables:

| Variable | Default | Purpose |
|---|---|---|
| `TORBOX_API_KEY` | *(wizard)* | From [torbox.app](https://torbox.app) > Settings > API |
| `CATBOX_MODE` | `false` | Lazy materialization via proxy URLs (recommended) |
| `CATBOX_HOST` | *(wizard)* | Externally reachable URL for proxy strm URLs |
| `CATBOX_IDLE_MINUTES` | `43200` | Idle time before torrent is released (30 days) |
| `QUALITY_PREFERENCE` | `1080p,2160p,720p` | Comma-separated preference order |
| `ALLOW_4K` | `true` | Allow 2160p releases |
| `EXCLUDE_REMUX` | `true` | Skip remux releases unless no alternatives |
| `EXCLUDE_CAM` | `true` | Skip CAM/TS/screener |
| `PREFER_WEBDL` | `true` | Prefer WEB-DL sources |
| `PREFER_HEVC` | `true` | Prefer HEVC encodes |
| `MIN_SEEDERS` | `3` | Minimum seeder count |
| `AUDIO_LANGUAGE_PREFERENCE` | *(empty)* | e.g. `nl,en` |
| `AUTO_UPGRADE_ENABLED` | `true` | Periodic upgrade scan |
| `MULTI_DEBRID_ENABLED` | `false` | RealDebrid fallback when TorBox misses |
| `WANTED_EPISODE_INTERVAL_MINUTES` | `60` | Interval for bounded missing-episode searches |
| `WANTED_FRESH_INTERVAL_MINUTES` | `15` | Fast lane for newly aired missing episodes |
| `STREMIO_ADDON_URLS` | *(empty)* | Comma-separated standard addon roots, including self-hosted Comet |
| `PLAYBACK_PROFILE` | `balanced` | Compatibility ranking: `balanced`, `apple_tv`, or `web` |
| `SAFE_NEXT_EPISODE_PREPARE` | `true` | Validate one following episode without CDN media reads |
| `KEEP_READY_ENABLED` | `false` | Keep started titles and next episodes in TorBox (at most 200, 10 adds an hour) |
| `IDENTITY_REPAIR_INTERVAL_HOURS` | `24` | Conservative virtual-item identity repair interval |
| `WEBDAV_ENABLED` | `false` | Serve library as virtual .mkv files (Plex) |
| `DISCORD_WEBHOOK_URL` | *(empty)* | Optional notifications (also configurable in Settings > Notifications) |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | *(empty)* | Optional notifications |
| `OPENSUBTITLES_API_KEY` | *(empty)* | Auto subtitle download |
| `TRAKT_CLIENT_ID` / `TRAKT_CLIENT_SECRET` | *(empty)* | Trakt app credentials, from [trakt.tv/oauth/applications](https://trakt.tv/oauth/applications) |
| `TRAKT_AUTO_REQUEST_CAP` / `MDBLIST_AUTO_REQUEST_CAP` | `10` | Max new items auto-requested per sync run |
| `AUTO_APPROVE_DAILY_LIMIT` / `AUTO_APPROVE_ACTOR_DAILY_LIMIT` | `5` | Daily budget for genre-rule fill / favorite-actor fill |
| `EXCLUDE_UNDERSIZED_RELEASES` | `true` | Reject releases too small to be real for their claimed quality + runtime |
| `METRICS_TOKEN` | *(empty)* | Bearer token for `/metrics` scraping |
| `MYCELIUM_BOT_TOKEN` | *(empty)* | Bearer token for the sanitized Discord status integration |

Supported debrid services are TorBox and optional RealDebrid. Premiumize is not
currently integrated.

---

## 📡 Observability

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness probe - wired to Docker `HEALTHCHECK` |
| `GET /healthz` | Deep readiness - 503 if scrapers down |
| `GET /metrics` | Prometheus, ~20 metrics. Requires auth (see Security) |
| `GET /health/discord/v1/summary` | Sanitized health, request, playability, dependency, and TorBox counts |
| `GET /health/discord/v1/events` | Cursor-based activity without paths, hashes, URLs, or requester identity |

A ready-made Grafana dashboard lives at [`assets/grafana-dashboard.json`](assets/grafana-dashboard.json).

---

## ⚠️ TorBox API rate limits

TorBox enforces two limits on `POST /torrents/createtorrent`, **per IP**:

| Limit | Window |
|---|---|
| 60 requests | per hour |
| 10 requests | per minute |

In Catbox mode (default), `createtorrent` is only called on first playback, not at add-time. Normal single-user usage stays well within the limits. All other endpoints: 5 req/s per IP.

---

## ❓ FAQ

<details>
<summary><b>How is this different from TMC?</b></summary>

TMC deletes the entire `.strm` library on restart, crashes during metadata builds, and has no UI for diagnosing what went wrong. Mycelium rebuilds the same idea with WAL-mode SQLite, per-IMDB mutexes, idempotency on webhooks, daily backups, a recovery wizard, and a dashboard so you can see what's happening.
</details>

<details>
<summary><b>How is this different from elfhosted's CatBox?</b></summary>

CatBox is a managed hosting service. Mycelium runs on your own hardware with your own TorBox account. The Catbox-style lazy mode is directly inspired by their work and credited as such.
</details>

<details>
<summary><b>Fixed strm vs Catbox mode - what's the difference?</b></summary>

**Fixed**: each `.strm` contains a direct TorBox CDN URL. Simple, but URLs expire after ~24h.

**Catbox mode**: each `.strm` contains `/stream/<token>`. Mycelium pre-warms at add-time, fetches a fresh CDN URL on every play. No URL rot, unlimited library size, but Mycelium must be running.
</details>

<details>
<summary><b>How does Plex work?</b></summary>

Use **Mycelium Spore**  -  see the [Spore section](#-mycelium-spore-experimental--work-in-progress) for setup. No rclone or FUSE required.
</details>

<details>
<summary><b>Does this work with Radarr / Sonarr?</b></summary>

Yes, for bulk migration. Admin > Radarr/Sonarr import pulls your entire monitored library in one click. For ongoing requests, use the built-in SPA or Seerr webhook - Mycelium doesn't act as a Radarr download client.
</details>

<details>
<summary><b>Will this run on a Raspberry Pi?</b></summary>

Probably. Memory footprint ~150 MB in Lite mode. The image ships ARM64 and ARMv7 variants. Untested.
</details>

<details>
<summary><b>My library disappeared after a restart!</b></summary>

The `./data` volume isn't mounted. Check `docker compose config` and verify `./data:/data`. If the DB is corrupted: Admin > Recovery wizard rebuilds it from the `.strm` files on disk.
</details>

<details>
<summary><b>I made a bad request and now it's stuck retrying.</b></summary>

Admin > Blacklist tab > add the offending hash. The blacklist auto-fills after `BLACKLIST_FAIL_THRESHOLD` consecutive failures (default 3).
</details>

---

## 🗺 Roadmap

See [open issues](https://github.com/corveck79/mycelium/issues) and [discussions](https://github.com/corveck79/mycelium/discussions).

---

## 🤝 Contributing

PRs and issues welcome. Keep changes focused, run the tests in `tests/`, and don't break the dashboard. Please don't open issues asking for piracy support - this is for legitimate TorBox subscribers managing their own content.

---

## 📜 License

[MIT](LICENSE). Do whatever, just don't blame me if your library disappears.

If you use Mycelium or build on top of it, a mention or link back to [github.com/corveck79/mycelium](https://github.com/corveck79/mycelium) is appreciated.

## 🙏 Credits

- [elfhosted](https://elfhosted.com) for the CatBox concept that inspired the lazy-materialize mode
- [TorBox](https://torbox.app) for being a solid debrid service
- [Jellyfin](https://jellyfin.org), [Jellyseerr](https://jellyseerr.dev), [Zilean](https://github.com/iPromKnight/zilean), [Torrentio](https://torrentio.strem.fun) for the ecosystem

---

<div align="center">
<sub>built with python, sqlite, and far too many regexes · made for self-hosters by a self-hoster</sub>
</div>

## Jellyfin login (opt-in)

`JELLYFIN_LOGIN_ENABLED=true` plus `JELLYFIN_AUTH_SERVER_ID` (ServerId from
`<JELLYFIN_URL>/System/Info/Public`) adds a "Sign in with Jellyfin" form to `/login`.
Code: `jellyfin_login.py`. Identity map: table `external_identities`
(provider `jellyfin`, server_id = pinned id, subject = Jellyfin user GUID as lower-case
32-hex without dashes) -> native `users.id`. Helpers in `db.py`:
`get_user_by_external_identity`, `link_external_identity` (explicit, used by import only),
`provision_external_user` (login path). New users are role `user`, `auto_approve=0`; role never
comes from Jellyfin. Existing local/OIDC accounts are never merged by username.
Tests: `tests/test_jellyfin_login.py`.

## Seerr compatibility API (opt-in)

Library badges use the same read-only presence check in discovery, details,
watchlists, requests and the compatibility API. An indexed virtual item with a
stream path takes precedence over an older failed processing attempt. Resolver
placeholders without a path do not count as library entries. This means the
title is indexed, not that its upstream stream has just passed a playback test.
Original processing status and errors remain in the database; reading a status
does not retry downloads or rewrite history. TMDB lookups include media type so
a movie cannot inherit the status of a TV series with the same numeric ID.

`seerr_compat.py` serves `/api/v1/{status,request,search,movie/<id>,tv/<id>}` (GET) and
`POST /api/v1/request` when `SEERR_COMPAT_ENABLED=true`, `SEERR_COMPAT_USER_ID` is an enabled
native admin and `SEERR_API_KEY` is set. `X-Api-Key` is compared in constant time; browser
sessions are never accepted. POST creates an approved native `user_requests` row for that admin
(all TV seasons), starts processing once, and is idempotent per (owner, type, tmdb id). Rows
without a `tt` IMDb id are never processed (400 "metadata identity unresolved").
Set `SEERR_URL` empty in both environment and database settings to disable old Seerr polling.
The limiter keys on `X-Real-IP`
only when the direct peer is inside `TRUSTED_PROXY_NETWORKS`.

For an existing proxy SSO account, configure `TRUSTED_PROXY_IDENTITY_NAMESPACE`
and `TRUSTED_PROXY_SUBJECT_HEADER`, then explicitly link that provider subject
with `db.link_external_identity(..., "proxy", namespace, subject)`. Restrict
`TRUSTED_PROXY_AUTH_HOSTS` and the trusted networks to the actual proxy.

Proxy sign-in also needs a secret that only the authenticating router adds.
The proxy's address shows that a request came through the proxy, not which
router it took: a router without forward-auth passes a client's own identity
headers along from the same address. Set `TRUSTED_PROXY_SECRET` (or
`TRUSTED_PROXY_SECRET_FILE`) to at least 32 random characters and have the
router that runs forward-auth first remove any client-sent
`X-Mycelium-Proxy-Secret` header (`TRUSTED_PROXY_SECRET_HEADER` renames it),
then add its own. Without a matching header, or with no secret configured, the
identity headers are ignored and the request is treated as anonymous. A secret
file the app's user cannot read, or a secret under 32 characters, is logged as
an error at most once a minute (never its content). The identity headers are
also ignored on `/webhook`, `/torbox-webhook`, `/health`, `/healthz`,
`/stream`, `/spore-stream`, `/spore-nfs`, `/assets` and `/static`, whatever the
request carries. A secret file is read on each proxied request, so rotating it
needs no restart: write the new value to the router and to the file. A value
set in the environment needs a restart. Sessions already signed in keep
working either way.
OIDC uses provider `oidc`, the configured issuer and the verified token subject.
Existing Jellyfin/local accounts are never claimed by matching SSO usernames.
Imported administrators can link both SSO and Jellyfin identities to one native
account. Disabled accounts stay disabled through every login path.

## Deployment branding

Set the environment-only `APP_NAME`, `APP_LOGO_URL` and `APP_FAVICON_URL` to
replace the visible identity. Mount artwork read-only under
`/app/static/branding` and use same-origin `/static/branding/...` URLs. A full
horizontal logo works best; preserve its aspect ratio. Version the URLs when
replacing an asset to refresh browser caches.

Login, setup, the classic admin header and the React sidebar share this
configuration. The page title and favicon are rendered before the app mounts.
A custom logo hides the upstream branded login background. With no custom
configuration, the upstream identity remains. This does not rename technical
service names or alter authentication, requests or library data.
