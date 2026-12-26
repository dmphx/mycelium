VERSION = "0.5.0-dev"

import logging
import os


def _env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value or ""


# Deployment branding. These are environment-only, not user-editable settings.
APP_NAME = _env("APP_NAME", "myc3l1um")
APP_LOGO_URL = _env("APP_LOGO_URL")
APP_FAVICON_URL = _env("APP_FAVICON_URL", "/static/mycelium-icon.svg")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be a number, got {raw!r}") from exc


TORBOX_API_KEY = _env("TORBOX_API_KEY", "")
TORBOX_BASE_URL = _env("TORBOX_BASE_URL", "https://api.torbox.app/v1/api")

ZILEAN_URL = _env("ZILEAN_URL", "")
ZILEAN_ENABLED = _env("ZILEAN_ENABLED", "false").lower() in ("1", "true", "yes")
# "external": call an existing iPromKnight/zilean HTTP service (ZILEAN_URL above).
# "native": run a built-in DMM hashlist index in SQLite, no separate service needed.
ZILEAN_MODE = _env("ZILEAN_MODE", "external")
ZILEAN_DB_PATH = _env("ZILEAN_DB_PATH", "/data/zilean_native.db")
# One-time bulk import from an existing external Zilean's Postgres database,
# for users switching to native mode who don't want to re-scrape from scratch.
# Only used when explicitly triggered (see /ui/api/zilean/import).
ZILEAN_PG_HOST = _env("ZILEAN_PG_HOST", "")
ZILEAN_PG_PORT = _env_int("ZILEAN_PG_PORT", 5432)
ZILEAN_PG_DB = _env("ZILEAN_PG_DB", "zilean")
ZILEAN_PG_USER = _env("ZILEAN_PG_USER", "postgres")
ZILEAN_PG_PASSWORD = _env("ZILEAN_PG_PASSWORD", "")

TORRENTIO_BASE_URL = _env("TORRENTIO_BASE_URL", "https://torrentio.strem.fun")
TORRENTIO_OPTS = _env("TORRENTIO_OPTS", "")

# MediaFusion (https://github.com/mhdzumair/MediaFusion). Stremio addon
# aggregator that fans out to Prowlarr indexers + its own scrapers. Note:
# MediaFusion only returns results for titles already present in its TMDB-
# synced metadata catalog (it's a browse-first system), so for the on-demand
# rebuild flow we prefer Prowlarr-direct (see below). Leave MediaFusion
# enabled too so it slowly populates and serves cached results back.
MEDIAFUSION_BASE_URL = _env("MEDIAFUSION_BASE_URL", "")
MEDIAFUSION_ENABLED  = _env("MEDIAFUSION_ENABLED", "false").lower() in ("1", "true", "yes")

# Generic Stremio stream addons, including self-hosted Comet. Multiple addon
# roots may be supplied as a comma-separated list. Each root must expose the
# standard /stream/{type}/{id}.json endpoint. This stays separate from
# MediaFusion so operators can add or remove search catalogs without a code
# change or a debrid subscription.
STREMIO_ADDON_URLS = [
    value.strip().rstrip("/")
    for value in _env("STREMIO_ADDON_URLS", "").split(",")
    if value.strip()
]
STREMIO_ADDON_TIMEOUT_SEC = _env_int("STREMIO_ADDON_TIMEOUT_SEC", 20)

# Prowlarr (https://prowlarr.com). Direct Newznab-style search across every
# configured indexer (Nyaa for anime, YTS, EZTV, TorrentGalaxy, Pirate Bay,
# Knaben, Internet Archive, LimeTorrents, MixtapeTorrent, Zilean, ...).
# Unlike MediaFusion this hits indexers live per call (no pre-seeded
# catalog required), which is the right shape for the on-demand pipeline.
PROWLARR_BASE_URL = _env("PROWLARR_BASE_URL", "")
PROWLARR_API_KEY  = _env("PROWLARR_API_KEY", "")
PROWLARR_ENABLED  = _env("PROWLARR_ENABLED", "false").lower() in ("1", "true", "yes")

JELLYFIN_URL = _env("JELLYFIN_URL", "")
JELLYFIN_API_KEY = _env("JELLYFIN_API_KEY", "")
# Jellyfin-backed dashboard login (default off). The pin is the Jellyfin
# ServerId (GET /System/Info/Public); logins are refused if the server answers
# with a different id, so a misrouted JELLYFIN_URL cannot mint sessions.
JELLYFIN_LOGIN_ENABLED = _env("JELLYFIN_LOGIN_ENABLED", "false").lower() in ("1", "true", "yes")
JELLYFIN_AUTH_SERVER_ID = _env("JELLYFIN_AUTH_SERVER_ID", "")

SEERR_URL = _env("SEERR_URL", "")
SEERR_API_KEY = _env("SEERR_API_KEY", "")
# Opt-in internal Seerr-compatible API (/api/v1/...) for the Discord/Onyx Media
# clients. Env-only. Requests are attributed to one explicit native admin user.
SEERR_COMPAT_ENABLED = _env("SEERR_COMPAT_ENABLED", "false").lower() in ("1", "true", "yes")
SEERR_COMPAT_USER_ID = _env("SEERR_COMPAT_USER_ID", "")

TMDB_API_KEY = _env("TMDB_API_KEY", "")

# Trakt.tv OAuth app credentials (create one at https://trakt.tv/oauth/applications).
# Per-user access/refresh tokens are stored in the users table after the device-code
# flow completes; these are only the app-level client id/secret.
TRAKT_CLIENT_ID = _env("TRAKT_CLIENT_ID", "")
TRAKT_CLIENT_SECRET = _env("TRAKT_CLIENT_SECRET", "")
# Cap on how many watchlist items a single sync run will auto-request, so a huge
# imported watchlist can't flood TorBox's createtorrent quota in one go.
TRAKT_AUTO_REQUEST_CAP = _env_int("TRAKT_AUTO_REQUEST_CAP", 10)

# MDBList: per-user API key (mdblist.com/preferences), no app-level credentials needed.
MDBLIST_AUTO_REQUEST_CAP = _env_int("MDBLIST_AUTO_REQUEST_CAP", 10)

LISTEN_HOST = _env("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = _env_int("LISTEN_PORT", 8088)

# Quality preferences  -  1080p first, 4K fallback, 720p last resort.
QUALITY_PREFERENCE = [q.strip() for q in _env("QUALITY_PREFERENCE", "1080p,2160p,720p").split(",") if q.strip()]
ALLOW_4K = _env("ALLOW_4K", "true").lower() in ("1", "true", "yes")
EXCLUDE_REMUX = _env("EXCLUDE_REMUX", "true").lower() in ("1", "true", "yes")
EXCLUDE_BLURAY = _env("EXCLUDE_BLURAY", "false").lower() in ("1", "true", "yes")
EXCLUDE_CAM = _env("EXCLUDE_CAM", "true").lower() in ("1", "true", "yes")
# Exclude Dolby Vision Profile 5 (single-layer, no HDR10 fallback). Profile 5
# releases have DV/DoVi in the name but no HDR10 alongside  -  they fail direct
# play on Jellyfin Android TV, Linux app, and most browser clients. Profile 8
# (DV + HDR10) works fine because it has an HDR10 base layer as fallback.
EXCLUDE_DV_P5 = _env("EXCLUDE_DV_P5", "true").lower() in ("1", "true", "yes")
# When true, never accept cam/telesync/screener even as a last resort (no
# "only cam available, allowing them" fallback). When false, cam is allowed
# only if it's the sole option.
STRICT_NO_CAM = _env("STRICT_NO_CAM", "false").lower() in ("1", "true", "yes")
# Reject candidates whose file size is implausibly small for their claimed
# quality and the title's real (TMDB) runtime  -  catches releases that lie
# about their quality (a cam mislabeled as "2160p") or aren't the full title
# at all (a trailer standing in for the movie).
EXCLUDE_UNDERSIZED_RELEASES = _env("EXCLUDE_UNDERSIZED_RELEASES", "true").lower() in ("1", "true", "yes")
PREFER_WEBDL = _env("PREFER_WEBDL", "true").lower() in ("1", "true", "yes")
PREFER_HEVC = _env("PREFER_HEVC", "true").lower() in ("1", "true", "yes")
# Minimum seeders to include a candidate (0 = no filter; unknown seeders always pass).
MIN_SEEDERS = _env_int("MIN_SEEDERS", 3)
# Maximum file size in GB to include a candidate (0 = no limit; unknown size always passes).
MAX_SIZE_GB = _env_int("MAX_SIZE_GB", 0)
# Audio language preference (comma-separated codes: nl, en, multi). Empty = no preference.
AUDIO_LANGUAGE_PREFERENCE = [l.strip().lower() for l in _env("AUDIO_LANGUAGE_PREFERENCE", "").split(",") if l.strip()]

# ── Release sanity check (mislabeled-pack guard) ──────────────────────────────
# When a requested title has no *properly* cached release, TorBox can still
# report a cache HIT on a hash that shares the imdb_id but is obviously not the
# requested single movie/episode  -  the classic case is a single-movie request
# latching onto a 525 GB "Complete Series" pack that happens to carry the same
# imdb_id (TMDB original_title collisions, e.g. "2099: The Soldier Protocol"
# scraping as "The.Wheel.2019.*"). Grabbing it marks the request success while
# playback 404s. These knobs let the pipeline reject such candidates at grab
# time so a wrong hash is never stored or marked success.
#
# A single movie whose total (or main-file) size exceeds this is almost always a
# pack/collection, not one film. 0 disables the size check.
#
# Default 100 (not ~25): this library holds many single 4K/2160p movies that
# legitimately run 25-90 GB (a 4K WEB-DL or upscaled remux of a long film), so a
# 25 GB cap flags hundreds of real movies. Multi-hundred-GB series packs and
# movie collections (the "525 GB Star Trek Complete Series" incident) sit well
# above 100 GB, and pack-NAMED collections are caught by SERIES_PACK_NAME_REGEX
# at any size, so 100 GB is the size backstop for packs with an innocent name.
MAX_MOVIE_SIZE_GB = _env_float("MAX_MOVIE_SIZE_GB", 100.0)
# Release names matching this regex are season/series/multi-title packs, never a
# single movie. Deliberately narrow (requires a digit/range/plural or an
# unambiguous multi-title word next to the pack word) so single films like
# "A Complete Unknown", "Season of the Witch" or "Seven Samurai (Criterion
# Collection)" are NOT caught. Empty disables it.
SERIES_PACK_NAME_REGEX = _env(
    "SERIES_PACK_NAME_REGEX",
    r"(?:"
    r"complete[\s._-]*(?:series|collection|seasons?|set|pack|saga|anthology)"
    r"|complete[\s._-]*(?:tv[\s._-]*)?show"
    r"|\bseasons\b"
    r"|\bseason[\s._-]*\d{1,2}[\s._-]*[-–][\s._-]*\d{1,2}\b"
    r"|\bseason[\s._-]*\d{1,2}\b"
    r"|\bs\d{1,2}[\s._-]*[-–][\s._-]*s?\d{1,2}\b"
    r"|\b\d{1,2}[\s._-]*[-–][\s._-]*\d{1,2}[\s._-]*seasons?\b"
    r"|\b(?:tri|du|quadri|penta|hexa)logy\b"
    r"|\b\d{1,3}[\s._-]*(?:movie|film)s?[\s._-]*(?:collection|pack|set|anthology)\b"
    r"|\b\d{2,3}[\s._-]*(?:movies|films)\b"
    r"|\bmega[\s._-]*pack\b"
    r"|\bbox[\s._-]?set\b"
    r"|\ball[\s._-]*\d{1,2}[\s._-]*(?:movies|films)\b"
    r")",
)
# When true, verify a chosen (usually cached) release actually resolves to a
# sane single video file that matches the request before writing its .strm and
# marking success. When nothing sane is cached the title stays 'wanted' instead.
VERIFY_RELEASE_BEFORE_GRAB = _env("VERIFY_RELEASE_BEFORE_GRAB", "true").lower() in ("1", "true", "yes")
# When true, a series episode or season pack never takes a release whose name
# carries another national version's qualifier: "The.Traitors.UK.S03" for The
# Traitors (US), "The.Traitors.2023.S04E01" for the 2022 UK show, or a
# Hindi-only release of an English show. Uses TMDB origin_country and
# first_air_date; unqualified names always pass. See release_sanity.
SERIES_IDENTITY_CHECK = _env("SERIES_IDENTITY_CHECK", "true").lower() in ("1", "true", "yes")
# Languages to hard-block (comma-separated codes, e.g. ru). Torrents detected as
# exclusively in a blocked language are filtered out before sorting.
EXCLUDE_LANGUAGES = [l.strip().lower() for l in _env("EXCLUDE_LANGUAGES", "").split(",") if l.strip()]
# Rank releases tagged only with a foreign dub (French VFF, Italian-only,
# Castellano, Hindi...) after English, MULTi and original-language releases.
# A dub of the title's own original language (TMDB) is never penalized.
DEPRIORITIZE_FOREIGN_DUBS = _env("DEPRIORITIZE_FOREIGN_DUBS", "true").lower() in ("1", "true", "yes")

# How long to wait for Torbox to make the torrent available before triggering Jellyfin scan.
TORBOX_POLL_INTERVAL_SEC = _env_int("TORBOX_POLL_INTERVAL_SEC", 2)
TORBOX_POLL_TIMEOUT_SEC = _env_int("TORBOX_POLL_TIMEOUT_SEC", 600)

WEBHOOK_SECRET = _env("WEBHOOK_SECRET", "")
# Separate secret guarding the TorBox completion-notification endpoint. Empty
# means unauthenticated (legacy behaviour); set it and configure the same
# value as the TorBox webhook signing header to reject spoofed callbacks.
TORBOX_WEBHOOK_SECRET = _env("TORBOX_WEBHOOK_SECRET", "")
METRICS_TOKEN  = _env("METRICS_TOKEN", "")   # optional Bearer token for /metrics scraping

DB_PATH = _env("DB_PATH", "/data/requests.db")

CATCHUP_ENABLED = _env("CATCHUP_ENABLED", "true").lower() in ("1", "true", "yes")
CATCHUP_DELAY_SEC = _env_int("CATCHUP_DELAY_SEC", 30)
CATCHUP_TAKE = _env_int("CATCHUP_TAKE", 20)

MEDIA_PATH = _env("MEDIA_PATH", "/data/media")
# strm_generator scans TorBox mylist and creates missing .strm files every N hours.
STRM_GENERATOR_INTERVAL_HOURS = _env_int("STRM_GENERATOR_INTERVAL_HOURS", 1)
MONITOR_INTERVAL_HOURS = _env_int("MONITOR_INTERVAL_HOURS", 6)
WANTED_EPISODE_INTERVAL_MINUTES = _env_int("WANTED_EPISODE_INTERVAL_MINUTES", 60)
WANTED_FRESH_INTERVAL_MINUTES = _env_int("WANTED_FRESH_INTERVAL_MINUTES", 15)
WANTED_FRESH_WINDOW_DAYS = _env_int("WANTED_FRESH_WINDOW_DAYS", 3)
WANTED_FRESH_BATCH = _env_int("WANTED_FRESH_BATCH", 12)
MOVIE_SYNC_INTERVAL_MINUTES = _env_int("MOVIE_SYNC_INTERVAL_MINUTES", 30)
MAX_RETRY_ATTEMPTS = _env_int("MAX_RETRY_ATTEMPTS", 10)

# Identity recovery is deliberately conservative. It repairs deterministic
# path/NFO/library mappings automatically and records ambiguous TMDB matches
# for operator review.
IDENTITY_REPAIR_INTERVAL_HOURS = _env_int("IDENTITY_REPAIR_INTERVAL_HOURS", 24)
# Weekly episode hygiene: quarantine never-played episodes past TMDB's last
# episode (phantom_cleanup) and fold per-season duplicates on seasons TMDB
# numbers by a running count (episode_scheme). 0 disables. The limit bounds
# how many items one episode-numbering run touches.
EPISODE_HYGIENE_INTERVAL_HOURS = _env_int("EPISODE_HYGIENE_INTERVAL_HOURS", 168)
EPISODE_HYGIENE_LIMIT = _env_int("EPISODE_HYGIENE_LIMIT", 500)
# The host lock directory must be bind-mounted as a directory (read-only is
# sufficient). Missing locks or invalid window settings defer destructive work.
EPISODE_HYGIENE_HOST_LOCK_DIR = _env("EPISODE_HYGIENE_HOST_LOCK_DIR", "/run/host-media-locks")
EPISODE_HYGIENE_TIMEZONE = _env("EPISODE_HYGIENE_TIMEZONE", _env("TZ", "UTC"))
EPISODE_HYGIENE_NIGHTLY_START = _env("EPISODE_HYGIENE_NIGHTLY_START", "01:00")
EPISODE_HYGIENE_NIGHTLY_END = _env("EPISODE_HYGIENE_NIGHTLY_END", "06:00")
IDENTITY_REPAIR_BATCH = _env_int("IDENTITY_REPAIR_BATCH", 500)

# Candidate ranking can be tuned for the dominant client family. "balanced"
# preserves the normal quality-first ordering, while apple_tv and web add
# compatibility preferences based on release-name metadata.
PLAYBACK_PROFILE = _env("PLAYBACK_PROFILE", "balanced").strip().lower()

# Prepare exactly one following episode after playback starts. Preparation
# searches metadata, batch-checks debrid availability, and validates the file
# mapping. It never fetches CDN media bytes or preloads a whole torrent.
SAFE_NEXT_EPISODE_PREPARE = _env("SAFE_NEXT_EPISODE_PREPARE", "true").lower() in ("1", "true", "yes")

# Automatic Jellyfin merge of duplicate movie versions (every N hours; 0 disables).
MERGE_VERSIONS_INTERVAL_HOURS = _env_int("MERGE_VERSIONS_INTERVAL_HOURS", 6)

# Debounce/coalesce Jellyfin full-library scans (jellyfin.refresh_library). Many
# code paths call it unconditionally; a burst of /Library/Refresh would otherwise
# trigger overlapping full scans that cancel-restart each other, pinning CPU and
# OOM-killing Jellyfin. Collapse a burst into one scan after this quiet window,
# then enforce a cooldown so scans fire no more often than the minimum interval.
JELLYFIN_REFRESH_DEBOUNCE_SEC = _env_int("JELLYFIN_REFRESH_DEBOUNCE_SEC", 30)
JELLYFIN_REFRESH_MIN_INTERVAL_SEC = _env_int("JELLYFIN_REFRESH_MIN_INTERVAL_SEC", 300)
# Turn the full-library scans off when Jellyfin's own daily schedule does them. New titles
# and deleted episodes are announced one folder at a time either way (media_servers.py).
JELLYFIN_FULL_REFRESH_ENABLED = _env("JELLYFIN_FULL_REFRESH_ENABLED", "true").lower() in ("1", "true", "yes")

# Cleanup/repair scan every N hours (0 disables).
CLEANUP_INTERVAL_HOURS = _env_int("CLEANUP_INTERVAL_HOURS", 24)

LOG_LEVEL = _env("LOG_LEVEL", "INFO").upper()

# ── Notifications ─────────────────────────────────────────────────────────────
DISCORD_WEBHOOK_URL = _env("DISCORD_WEBHOOK_URL", "")
TELEGRAM_BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = _env("TELEGRAM_CHAT_ID", "")
NOTIFY_ON_SUCCESS = _env("NOTIFY_ON_SUCCESS", "true").lower() in ("1", "true", "yes")
NOTIFY_ON_FAILURE = _env("NOTIFY_ON_FAILURE", "true").lower() in ("1", "true", "yes")

# ── Failed-hash blacklist ─────────────────────────────────────────────────────
# Hashes that fail to add to TorBox this many times are skipped on future searches.
BLACKLIST_FAIL_THRESHOLD = _env_int("BLACKLIST_FAIL_THRESHOLD", 3)

# ── Catbox-style lazy materialization ─────────────────────────────────────────
# When enabled, .strm files contain a proxy URL pointing to /stream/<token>.
# The torrent is only added to TorBox when playback starts, and released after
# CATBOX_IDLE_MINUTES of inactivity. Stays within TorBox 30-day retention.
CATBOX_MODE = _env("CATBOX_MODE", "false").lower() in ("1", "true", "yes")
# Externally reachable host for the proxy URL written into .strm files.
# Example: http://192.168.1.50:8088 (must be reachable from Jellyfin).
# No default  -  set this in the setup wizard or .env, or .strm files will be broken.
CATBOX_HOST = _env("CATBOX_HOST", "")
CATBOX_IDLE_MINUTES = _env_int("CATBOX_IDLE_MINUTES", 1440)
CATBOX_GC_INTERVAL_MINUTES = _env_int("CATBOX_GC_INTERVAL_MINUTES", 10)
# True lazy materialization: on import, only verify the release is cached and
# register a virtual .strm  -  defer createtorrent to first playback. Massively
# reduces createtorrent (60/hour) usage for large libraries. Movies only for now.
CATBOX_LAZY_ADD = _env("CATBOX_LAZY_ADD", "false").lower() in ("1", "true", "yes")
# Keep the titles people are likely to play next in TorBox: what somebody started
# and the next episode of what somebody watched. See keep_ready.py for the limits.
KEEP_READY_ENABLED = _env("KEEP_READY_ENABLED", "false").lower() in ("1", "true", "yes")
# Pre-add the torrent to TorBox in the background when a .strm is created,
# so first playback is instant instead of waiting for createtorrent.
# Only fires for cached torrents (no slot cost). Falls back to catbox on failure.
CATBOX_PRELOAD = _env("CATBOX_PRELOAD", "false").lower() in ("1", "true", "yes")

# ── DB backup ─────────────────────────────────────────────────────────────────
BACKUP_INTERVAL_HOURS = _env_int("BACKUP_INTERVAL_HOURS", 24)

# ── Retry backoff ─────────────────────────────────────────────────────────────
# Schedule failed requests for retry on exponential backoff (minutes).
RETRY_BACKOFF_MINUTES = [int(x) for x in _env("RETRY_BACKOFF_MINUTES", "60,360,1440").split(",") if x.strip()]
RETRY_QUEUE_INTERVAL_MINUTES = _env_int("RETRY_QUEUE_INTERVAL_MINUTES", 15)

# TorBox requestdl is intermittently flaky: it returns HTTP 5xx (usually 500)
# or 429 (rate-limit, typically when several ffmpeg probes hit the same file at
# once on a first play) and recovers within seconds, so the same token succeeds
# on a quick retry. Without retrying, a blip surfaces to Jellyfin as a fatal
# player error (mycelium 404). Retry transient 5xx / 429 / network errors
# REQUESTDL_RETRIES times (total attempts, incl. the first) with a linear
# backoff of BACKOFF_MS*attempt. The other 4xx (auth / gone / bad request) are
# deterministic and never retried.
REQUESTDL_RETRIES = _env_int("REQUESTDL_RETRIES", 4)
REQUESTDL_BACKOFF_MS = _env_int("REQUESTDL_BACKOFF_MS", 600)
# On a 429 we honor the server's Retry-After header when present, but never wait
# longer than this many seconds (a large suggested delay would stall playback
# past ffmpeg's own timeout); above the cap we fall back to the linear backoff.
REQUESTDL_RETRY_AFTER_CAP_SEC = _env_int("REQUESTDL_RETRY_AFTER_CAP_SEC", 5)

# Preload CDN-cache pacing. The catbox preload loop calls requestdl once per
# episode token with no spacing, and up to PRELOAD_CONCURRENCY shows preload at
# once, so a few season packs stampede TorBox requestdl into a sustained 429.
# A failed (429) requestdl skips the slow spore probe, so the loop then fires
# the next file almost instantly, which keeps the rate limit tripped (a feedback
# loop). Gate preload requestdl calls to one per MIN_INTERVAL globally, and cap
# concurrent preload threads. Interactive playback (/stream and /spore-stream)
# does NOT go through this gate and stays low latency. Set INTERVAL to 0 to
# restore the old un-paced behavior.
PRELOAD_REQUESTDL_MIN_INTERVAL_SEC = _env_float("PRELOAD_REQUESTDL_MIN_INTERVAL_SEC", 1.5)
PRELOAD_CONCURRENCY = _env_int("PRELOAD_CONCURRENCY", 2)
# Preload circuit breaker. When TorBox trips its account-wide requestdl rate
# limit it returns 429 with a Retry-After (observed up to ~130s). Rather than
# the preload loop poking it every few seconds for the whole window, record the
# cooldown and pause preload requestdl until it passes, capped at this many
# seconds so a pathological Retry-After cannot freeze preload. Set to 0 to
# disable the breaker. Interactive playback is never gated by this.
PRELOAD_BREAKER_MAX_COOLDOWN_SEC = _env_int("PRELOAD_BREAKER_MAX_COOLDOWN_SEC", 600)

# Default cooldown applied when requestdl fails without a usable Retry-After:
# any 5xx, or a 429 whose Retry-After header is missing or unparseable. Without
# this the breaker only armed on 429+Retry-After, so a TorBox 5xx storm sailed
# straight through and the background loops kept hammering requestdl, starving
# interactive playback that shares the endpoint. Capped by the max above; set to
# 0 to disable the default-cooldown behavior.
PRELOAD_BREAKER_DEFAULT_COOLDOWN_SEC = _env_int("PRELOAD_BREAKER_DEFAULT_COOLDOWN_SEC", 30)

# ── Auto-upgrade ──────────────────────────────────────────────────────────────
# Periodically check for higher-quality cached releases and upgrade existing strm.
AUTO_UPGRADE_ENABLED = _env("AUTO_UPGRADE_ENABLED", "true").lower() in ("1", "true", "yes")
AUTO_UPGRADE_INTERVAL_HOURS = _env_int("AUTO_UPGRADE_INTERVAL_HOURS", 24)

# Re-search "wanted" movies (no acceptable release found yet) on this interval.
WANTED_RECHECK_INTERVAL_HOURS = _env_int("WANTED_RECHECK_INTERVAL_HOURS", 12)

# ── Season pack consolidation ─────────────────────────────────────────────────
# When a season is complete, try to swap N per-episode torrents for 1 season pack.
SEASON_PACK_CONSOLIDATION_ENABLED = _env("SEASON_PACK_CONSOLIDATION_ENABLED", "true").lower() in ("1","true","yes")
SEASON_PACK_CHECK_INTERVAL_HOURS = _env_int("SEASON_PACK_CHECK_INTERVAL_HOURS", 12)

# ── Trending pre-cache ────────────────────────────────────────────────────────
# Auto-add TMDB trending movies if cached on TorBox. 0 disables.
TRENDING_PRECACHE_COUNT = _env_int("TRENDING_PRECACHE_COUNT", 0)
TRENDING_CHECK_INTERVAL_HOURS = _env_int("TRENDING_CHECK_INTERVAL_HOURS", 24)

# Optional extra auto-add categories. 0 disables each.
TRENDING_TV_COUNT = _env_int("TRENDING_TV_COUNT", 0)
POPULAR_MOVIE_COUNT = _env_int("POPULAR_MOVIE_COUNT", 0)
POPULAR_TV_COUNT = _env_int("POPULAR_TV_COUNT", 0)
NETFLIX_NL_TOP_COUNT = _env_int("NETFLIX_NL_TOP_COUNT", 0)
PRIME_NL_TOP_COUNT = _env_int("PRIME_NL_TOP_COUNT", 0)
DISNEY_NL_TOP_COUNT = _env_int("DISNEY_NL_TOP_COUNT", 0)
AUTO_ADD_MIN_RATING = float(_env("AUTO_ADD_MIN_RATING", "6.0"))
AUTO_ADD_MIN_VOTES = _env_int("AUTO_ADD_MIN_VOTES", 100)
AUTO_ADD_REGION = _env("AUTO_ADD_REGION", "NL")

# Per-genre auto-approve (year-ranged genre fill) + favorite-actor auto-request.
# Genre rules themselves are configured at runtime (AUTO_APPROVE_GENRE_RULES,
# a JSON list) since they're a variable-length list, not a scalar env var.
AUTO_APPROVE_DAILY_LIMIT = _env_int("AUTO_APPROVE_DAILY_LIMIT", 5)
AUTO_APPROVE_ACTOR_DAILY_LIMIT = _env_int("AUTO_APPROVE_ACTOR_DAILY_LIMIT", 5)
AUTO_APPROVE_INTERVAL_HOURS = _env_int("AUTO_APPROVE_INTERVAL_HOURS", 24)

# ── Radarr / Sonarr import ────────────────────────────────────────────────────
RADARR_URL = _env("RADARR_URL", "")
RADARR_API_KEY = _env("RADARR_API_KEY", "")
SONARR_URL = _env("SONARR_URL", "")
SONARR_API_KEY = _env("SONARR_API_KEY", "")

# ── Health-aware processing ───────────────────────────────────────────────────
# Cache health status for this many seconds; skip services that recently failed.
HEALTH_CACHE_SECONDS = _env_int("HEALTH_CACHE_SECONDS", 60)

# ── OpenSubtitles ─────────────────────────────────────────────────────────────
OPENSUBTITLES_API_KEY = _env("OPENSUBTITLES_API_KEY", "")
OPENSUBTITLES_USER_AGENT = _env("OPENSUBTITLES_USER_AGENT", "Mycelium v1.0")
OPENSUBTITLES_LANGUAGES = [l.strip().lower() for l in _env("OPENSUBTITLES_LANGUAGES", "").split(",") if l.strip()]

# ── Continue-watching priority ────────────────────────────────────────────────
CONTINUE_WATCHING_INTERVAL_MINUTES = _env_int("CONTINUE_WATCHING_INTERVAL_MINUTES", 60)

# ── TorBox quota warning ──────────────────────────────────────────────────────
# Disabled by default  -  TorBox paid plans don't have hard storage limits.
# Set QUOTA_CHECK_INTERVAL_HOURS > 0 to enable.
QUOTA_WARN_TORRENT_COUNT = _env_int("QUOTA_WARN_TORRENT_COUNT", 999999)
QUOTA_WARN_SIZE_GB = _env_int("QUOTA_WARN_SIZE_GB", 999999)
QUOTA_CHECK_INTERVAL_HOURS = _env_int("QUOTA_CHECK_INTERVAL_HOURS", 0)

# ── Multi-debrid (RealDebrid fallback) ────────────────────────────────────────
MULTI_DEBRID_ENABLED = _env("MULTI_DEBRID_ENABLED", "false").lower() in ("1", "true", "yes")
REALDEBRID_API_KEY = _env("REALDEBRID_API_KEY", "")
REALDEBRID_BASE_URL = _env("REALDEBRID_BASE_URL", "https://api.real-debrid.com/rest/1.0")

# ── Mycelium Spore (Plex) ────────────────────────────────────────────────────
# Stub .mkv library + transcoder wrapper. See spore/ directory for setup.
SPORE_ENABLED    = _env("SPORE_ENABLED", "false").lower() in ("1", "true", "yes")
SPORE_MEDIA_PATH = _env("SPORE_MEDIA_PATH", "/data/plex-media")

# Progression-aware Plex enrichment. Disabled by default for upstream users;
# production enables it only when Plex can see ENRICHMENT_CACHE_DIR at the same
# absolute path. It stages real media while idle, generates native Plex marker
# and preview artifacts, then restores the original Spore stubs.
ENRICHMENT_ENABLED = _env("ENRICHMENT_ENABLED", "false").lower() in ("1", "true", "yes")
ENRICHMENT_INTERVAL_MINUTES = _env_int("ENRICHMENT_INTERVAL_MINUTES", 15)
ENRICHMENT_SESSION_POLL_SECONDS = max(5, _env_int("ENRICHMENT_SESSION_POLL_SECONDS", 15))
ENRICHMENT_SEASON_CAP = min(12, max(1, _env_int("ENRICHMENT_SEASON_CAP", 12)))
ENRICHMENT_NEXT_SEASON_EPISODES = min(
    2, max(0, _env_int("ENRICHMENT_NEXT_SEASON_EPISODES", 2))
)
ENRICHMENT_CACHE_DIR = _env("ENRICHMENT_CACHE_DIR", "/mnt/spore-cache/analysis")
ENRICHMENT_MAX_BATCH_GB = max(1, _env_int("ENRICHMENT_MAX_BATCH_GB", 160))
ENRICHMENT_MIN_FREE_GB = max(1, _env_int("ENRICHMENT_MIN_FREE_GB", 25))
ENRICHMENT_LEASE_SECONDS = max(3600, _env_int("ENRICHMENT_LEASE_SECONDS", 28800))
ENRICHMENT_MAX_ATTEMPTS = min(5, max(1, _env_int("ENRICHMENT_MAX_ATTEMPTS", 5)))
ENRICHMENT_RETRY_BASE_SECONDS = max(
    60, _env_int("ENRICHMENT_RETRY_BASE_SECONDS", 900)
)
ENRICHMENT_ANALYZE_TIMEOUT_SECONDS = max(
    60, _env_int("ENRICHMENT_ANALYZE_TIMEOUT_SECONDS", 1800)
)

# When a stub's video format is corrected, ask Plex to analyze that one title at once;
# a folder scan would not read the format again. Needs PLEX_URL and PLEX_TOKEN. Titles
# with a part outside the stub libraries are never analyzed.
PLEX_FORMAT_NOTICE_ENABLED = _env("PLEX_FORMAT_NOTICE_ENABLED", "false").lower() in ("1", "true", "yes")
PLEX_FORMAT_NOTICE_PER_HOUR = min(120, max(1, _env_int("PLEX_FORMAT_NOTICE_PER_HOUR", 30)))

# Durable targeted Plex scan spool. Legacy keeps compatibility with existing
# host drainers until they are upgraded to the versioned JSON contract.
PLEX_SCAN_QUEUE_MODE = _env("PLEX_SCAN_QUEUE_MODE", "legacy").lower()
PLEX_SCAN_SPOOL_DIR = _env("PLEX_SCAN_SPOOL_DIR", "/data/plex-scan-spool")

# ── WebDAV server (Plex / Emby compatibility) ─────────────────────────────────
# When enabled, serves the .strm library as virtual .mkv files at /dav/...
# Mount via davfs2 on the DSM host so Plex (or any other media server) can
# scan and stream from a normal-looking filesystem path.
WEBDAV_ENABLED = _env("WEBDAV_ENABLED", "false").lower() in ("1", "true", "yes")
WEBDAV_PATH_PREFIX = _env("WEBDAV_PATH_PREFIX", "/dav")
WEBDAV_URL_CACHE_TTL_SECONDS = _env_int("WEBDAV_URL_CACHE_TTL_SECONDS", 3600)

# ── Authentication (opt-in) ──────────────────────────────────────────────────
# When AUTH_ENABLED is true the dashboard and JSON APIs require a session
# cookie. Set the password via the setup wizard or the Settings tab; on
# first login a plain AUTH_PASSWORD is upgraded to a scrypt hash and the
# plain copy is wiped.
AUTH_ENABLED = _env("AUTH_ENABLED", "false").lower() in ("1", "true", "yes")
AUTH_USERNAME = _env("AUTH_USERNAME", "admin")
AUTH_PASSWORD = _env("AUTH_PASSWORD", "")  # plain (will be upgraded), or empty
AUTH_SESSION_SECRET = _env("AUTH_SESSION_SECRET", "mycelium-please-change-me")
COOKIE_SECURE = _env("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")

# Explicit opt-in for unauthenticated mode. When true, the dashboard and JSON
# APIs accept any caller as admin (legacy single-user behaviour). When false
# (default), startup refuses unless AUTH_ENABLED, OIDC_ENABLED, or
# TRUSTED_PROXY_AUTH is configured. Setting this true on an internet-exposed
# port grants full admin to anyone who reaches the listener.
INSECURE_ALLOW_ANON = _env("INSECURE_ALLOW_ANON", "false").lower() in ("1", "true", "yes")

# Trust an upstream proxy that does auth (Authelia / Authentik / Traefik /
# Cloudflare Access). Only honoured when the request originates from a
# trusted network so headers can't be spoofed from the public internet.
TRUSTED_PROXY_AUTH = _env("TRUSTED_PROXY_AUTH", "false").lower() in ("1", "true", "yes")
TRUSTED_PROXY_USER_HEADER = _env("TRUSTED_PROXY_USER_HEADER", "X-Forwarded-User")
TRUSTED_PROXY_NETWORKS = _env(
    "TRUSTED_PROXY_NETWORKS",
    "127.0.0.1/32",
)

# ── OIDC (native single sign-on, opt-in) ──────────────────────────────────────
# Works with Authelia, Authentik, Keycloak, Google Workspace, Auth0, Okta, etc.
# Register a redirect URI of <public-url>/oidc/callback at your provider.
# Env-only comma list of Host values on which trusted-proxy identity headers are
# honoured; empty = any host (legacy). Set it so a public host ignores the header.
TRUSTED_PROXY_AUTH_HOSTS = _env("TRUSTED_PROXY_AUTH_HOSTS", "")
TRUSTED_PROXY_IDENTITY_NAMESPACE = _env("TRUSTED_PROXY_IDENTITY_NAMESPACE", "")
TRUSTED_PROXY_SUBJECT_HEADER = _env("TRUSTED_PROXY_SUBJECT_HEADER", "X-Forwarded-Sub")
OIDC_ENABLED = _env("OIDC_ENABLED", "false").lower() in ("1", "true", "yes")
OIDC_ISSUER_URL = _env("OIDC_ISSUER_URL", "")
OIDC_CLIENT_ID = _env("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = _env("OIDC_CLIENT_SECRET", "")
OIDC_SCOPES = _env("OIDC_SCOPES", "openid email profile")
OIDC_USER_CLAIM = _env("OIDC_USER_CLAIM", "preferred_username")
OIDC_PROVIDER_NAME = _env("OIDC_PROVIDER_NAME", "SSO")
# Name of the OIDC `groups` claim entry that grants admin role on first login.
# Membership is re-evaluated on every login: dropping out of the group demotes
# the DB user to role='user' on the next sign-in.
OIDC_GROUPS_CLAIM = _env("OIDC_GROUPS_CLAIM", "groups")
OIDC_ADMIN_GROUP  = _env("OIDC_ADMIN_GROUP", "admins")


def _env_choice(name: str, default: str, allowed: tuple) -> str:
    """Environment-only enum. An unrecognised value refuses to start (fail closed)."""
    raw = os.environ.get(name)
    value = default if raw is None or raw.strip() == "" else raw.strip()
    if value not in allowed:
        raise RuntimeError(f"Environment variable {name} must be one of {', '.join(allowed)}")
    return value


# linked_only: a sign-in must match an identity link that already exists.
# provision: an unknown identity gets a new ordinary user (role user, no auto approve).
OIDC_ADMISSION_MODE = _env_choice("OIDC_ADMISSION_MODE", "linked_only", ("linked_only", "provision"))
# preserve: the stored role is never rewritten by a sign-in.
# groups: the role is set exactly from OIDC_ADMIN_GROUP membership on every sign-in,
# including demotion when the group is gone.
OIDC_ROLE_POLICY = _env_choice("OIDC_ROLE_POLICY", "preserve", ("preserve", "groups"))


def configure_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


# Signed integration API (environment-only, off by default). No routes read these
# until the integration blueprint is wired; JWKS files are local paths, never URLs.
INTEGRATION_ENABLED = _env("INTEGRATION_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
# Request writes stay off until they are switched on separately from the receiver.
INTEGRATION_REQUEST_WRITES = _env("INTEGRATION_REQUEST_WRITES", "false").strip().lower() in ("1", "true", "yes", "on")
INTEGRATION_ISSUER = _env("INTEGRATION_ISSUER")
INTEGRATION_SERVER_GUID = _env("INTEGRATION_SERVER_GUID").strip().lower()
INTEGRATION_VIEWER_JWKS_PATH = _env("INTEGRATION_VIEWER_JWKS_PATH")
INTEGRATION_SERVICE_JWKS_PATH = _env("INTEGRATION_SERVICE_JWKS_PATH")
