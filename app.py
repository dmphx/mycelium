import hmac
import json as _json
import logging
import os.path as _path
import re
import threading
import hashlib
import native_request_scopes as native_scopes

from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, send_file, stream_with_context, url_for

import auto_approve
import backup
import catbox
import nfo_generator
import catchup
import cleanup
import config as cfg
import continue_watching
import db
import discord_integration
import enrichment
import health
import identity_repair
import jellyfin
import library_sync
import library_status
import log_buffer
import maintenance
import monitor
import notify
import processor
import playback_guard
import recovery
import retry_queue
import spore_readthrough
import stats
import strm_generator
import tmdb
import torbox
import torrentio
import trending
import upgrader
import watchdog
import zilean
from config import (
    AUTO_APPROVE_INTERVAL_HOURS,
    AUTO_UPGRADE_ENABLED,
    AUTO_UPGRADE_INTERVAL_HOURS,
    BACKUP_INTERVAL_HOURS,
    CATBOX_GC_INTERVAL_MINUTES,
    CATBOX_MODE,
    CATCHUP_ENABLED,
    CLEANUP_INTERVAL_HOURS,
    CONTINUE_WATCHING_INTERVAL_MINUTES,
    LISTEN_HOST,
    LISTEN_PORT,
    MERGE_VERSIONS_INTERVAL_HOURS,
    METRICS_TOKEN,
    MONITOR_INTERVAL_HOURS,
    MOVIE_SYNC_INTERVAL_MINUTES,
    QUOTA_CHECK_INTERVAL_HOURS,
    QUOTA_WARN_SIZE_GB,
    QUOTA_WARN_TORRENT_COUNT,
    RETRY_QUEUE_INTERVAL_MINUTES,
    SEASON_PACK_CHECK_INTERVAL_HOURS,
    SEASON_PACK_CONSOLIDATION_ENABLED,
    STRM_GENERATOR_INTERVAL_HOURS,
    TORBOX_WEBHOOK_SECRET,
    TRENDING_CHECK_INTERVAL_HOURS,
    TRENDING_PRECACHE_COUNT,
    WANTED_EPISODE_INTERVAL_MINUTES,
    WANTED_FRESH_INTERVAL_MINUTES,
    WEBHOOK_SECRET,
    configure_logging,
)
from webhook_parser import IgnoreEvent, MediaRequest, WebhookError, parse

configure_logging()
log_buffer.install()
log = logging.getLogger("mycelium")

# ── Startup gate: refuse to run unauthenticated unless explicitly opted in ───
# Without this gate, a deploy with no auth config + an exposed port hands full
# admin to any caller. INSECURE_ALLOW_ANON=true preserves the legacy single
# user experience for local development.
if not (cfg.AUTH_ENABLED or cfg.OIDC_ENABLED or cfg.TRUSTED_PROXY_AUTH or cfg.INSECURE_ALLOW_ANON):
    import sys as _sys
    log.error(
        "Refusing to start: no authentication configured. Set one of "
        "AUTH_ENABLED, OIDC_ENABLED, TRUSTED_PROXY_AUTH, or "
        "INSECURE_ALLOW_ANON=true (acknowledges that the dashboard is open "
        "to any caller that reaches the listener)."
    )
    _sys.exit(1)

APP_VERSION = "0.6.3-onyx"

with open(_path.join(_path.dirname(__file__), "releases.json"), encoding="utf-8") as _f:
    RELEASES: list[dict] = _json.load(_f)

db.init()

import settings as _settings_mod
import os as _os
from pathlib import Path
LITE_MODE: bool = (
    _settings_mod.get("LITE_MODE", False)
    or _os.getenv("LITE_MODE", "").lower() in ("1", "true", "yes")
)
if LITE_MODE:
    log.info("LITE_MODE enabled  -  heavy background schedulers and startup tasks disabled")

app = Flask(__name__, static_folder="static", static_url_path="/static")

# Session cookies are signed with AUTH_SESSION_SECRET. The default value is
# a hard-coded public string, so anyone running auth with the default can
# forge cookies for any user. This hardened fork fails closed: refuse to
# start when any auth mechanism is active and the secret is still the
# default, rather than silently auto-generating one (upstream's fallback
# below still applies to anon deploys, where no session is ever issued).
_DEFAULT_SESSION_SECRET = "mycelium-please-change-me"
_secret = (cfg.AUTH_SESSION_SECRET or "").strip()
_auth_active = cfg.AUTH_ENABLED or cfg.OIDC_ENABLED or cfg.TRUSTED_PROXY_AUTH
if not _secret or _secret == _DEFAULT_SESSION_SECRET:
    if _auth_active:
        import sys as _sys
        log.error(
            "Refusing to start: AUTH_SESSION_SECRET is unset or default while "
            "auth is enabled. Set it to a long random string (e.g. "
            "`openssl rand -hex 32`). Session cookies signed with the default "
            "value are forgeable by anyone with access to the source."
        )
        _sys.exit(1)
    log.warning(
        "AUTH_SESSION_SECRET is unset or default. OK for INSECURE_ALLOW_ANON "
        "mode (no sessions are issued), but set a real secret before enabling "
        "any auth method."
    )
    _secret = _DEFAULT_SESSION_SECRET
cfg.AUTH_SESSION_SECRET = _secret
import secrets as _secrets_mod
_session_secret = cfg.AUTH_SESSION_SECRET
if _session_secret == "mycelium-please-change-me":
    # Never sign session cookies with the well-known default - anyone could
    # forge an admin session. Auto-generate and persist one instead, same
    # pattern as WEBHOOK_SECRET_AUTO below.
    _session_secret = _settings_mod.get("AUTH_SESSION_SECRET_AUTO", "")
    if not _session_secret:
        _session_secret = _secrets_mod.token_urlsafe(32)
        _settings_mod.set("AUTH_SESSION_SECRET_AUTO", _session_secret)
        log.info("Auto-generated AUTH_SESSION_SECRET - set your own in the environment to keep sessions valid across DB restores")
    else:
        log.debug("Using auto-generated AUTH_SESSION_SECRET from settings")
if not WEBHOOK_SECRET:
    _stored = _settings_mod.get("WEBHOOK_SECRET_AUTO", "")
    if not _stored:
        _stored = _secrets_mod.token_urlsafe(32)
        _settings_mod.set("WEBHOOK_SECRET_AUTO", _stored)
        log.info("Auto-generated WEBHOOK_SECRET - copy from Admin > Settings > Webhooks to your Seerr config")
    else:
        log.debug("Using auto-generated WEBHOOK_SECRET from settings")
app.secret_key = _session_secret
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = cfg.COOKIE_SECURE

# CSRF protection on all state-changing endpoints; external webhooks opt out below.
from flask_wtf.csrf import CSRFProtect, generate_csrf
_csrf = CSRFProtect(app)

# Some admin/UI POST endpoints below are @_csrf.exempt so non-browser automation
# (ops/Cronicle scripts, curl on the trusted network authing via the trusted-proxy
# header) can call them without a rotating CSRF token. That exemption must NOT
# cover browser callers: a browser always sends the session cookie, so a cross-site
# POST could ride it. @_browser_csrf re-imposes CSRF validation only when the request
# carries our session cookie (a browser). Cookieless automation is unaffected. The
# SPA already sends X-CSRFToken on every non-GET (frontend/src/api.ts), so the UI is
# unchanged. (SESSION_COOKIE_SAMESITE=Lax above already blocks the cross-site cookie;
# this is defense in depth.)
from flask_wtf.csrf import validate_csrf as _validate_csrf
from functools import wraps as _wraps
_SESSION_COOKIE = app.config.get("SESSION_COOKIE_NAME") or "session"

def _browser_csrf(view):
    @_wraps(view)
    def _wrapped(*args, **kwargs):
        if request.cookies.get(_SESSION_COOKIE):
            token = (request.headers.get("X-CSRFToken")
                     or request.headers.get("X-CSRF-Token")
                     or (request.form.get("csrf_token") if request.form else None))
            try:
                _validate_csrf(token)
            except Exception:
                abort(400, description="CSRF token missing or invalid")
        return view(*args, **kwargs)
    return _wrapped


@app.after_request
def _security_headers(response):
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-XSS-Protection", "1; mode=block")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    return response


@app.context_processor
def _inject_csrf_token():
    return {"csrf_token": generate_csrf, "brand": {
        "name": cfg.APP_NAME,
        "logo_url": cfg.APP_LOGO_URL,
        "favicon_url": cfg.APP_FAVICON_URL,
    }}


# Rate limiter  -  applied selectively to auth endpoints.
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import auth as _auth_for_limiter
limiter = Limiter(
    key_func=_auth_for_limiter.rate_limit_key,
    app=app,
    default_limits=[],  # opt-in per route
    storage_uri="memory://",
)

import plugin_loader
if not LITE_MODE:
    plugin_loader.load_all(app)

import auth
import oidc
import jellyfin_login
import seerr_compat
auth.install_before_request(app)
oidc.install(app)


@app.get("/login")
def login_view():
    return render_template("login.html",
                            error=request.args.get("error"),
                            next=request.args.get("next", ""),
                            oidc_enabled=oidc.is_enabled(),
                            oidc_provider=oidc.provider_name(),
                            jellyfin_enabled=jellyfin_login.is_enabled(),
                            password_enabled=bool(cfg.AUTH_ENABLED or
                                                   __import__("settings").get("AUTH_PASSWORD_HASH", "")))


@app.post("/login")
@limiter.limit("5 per minute; 30 per hour")
def login_submit():
    from flask import session as _session
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    nxt = request.form.get("next") or "/"
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        nxt = "/"
    if request.form.get("method") == "jellyfin":
        _session.clear()
        if jellyfin_login.login(username, password, _session):
            return redirect(nxt)
        return redirect(url_for("login_view", error="1", next=nxt))
    if auth.attempt_login(username, password):
        _session["user"] = username
        return redirect(nxt)
    return redirect(url_for("login_view", error="1", next=nxt))


@app.get("/logout")
def logout_view():
    from flask import session as _session
    _session.clear()
    return redirect(url_for("login_view"))


@app.post("/ui/set-password")
@auth.require_auth
def ui_set_password():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    new_pw = request.form.get("password") or ""
    if len(new_pw) < 6:
        flash("Password must be at least 6 characters", "err")
        return redirect(url_for("ui_dashboard") + "#settings")
    auth.set_password(new_pw)
    flash("Password updated", "ok")
    return redirect(url_for("ui_dashboard") + "#settings")


@app.post("/ui/api/me/password")
@auth.require_auth
def ui_api_me_password():
    """Let users change their own password."""
    rec = auth.current_user_record()
    if not rec or not rec.get("id"):
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True) or {}
    current = p.get("current", "")
    new_pw = p.get("password", "")
    if len(new_pw) < 6:
        return jsonify(error="Password must be at least 6 characters"), 400
    if not auth._verify_hashed(current, rec.get("password_hash", "")):
        return jsonify(error="Current password is incorrect"), 400
    auth.change_user_password(rec["id"], new_pw)
    return jsonify(ok=True)


# ---- spore-nfs cached/size status cache ---------------------------------
# Per-token (cached, real_size), refreshed in the background with a single
# batched checkcached sweep so /spore-nfs/tree and /spore-nfs/size answer
# instantly, with no per-file TorBox call during a Plex library scan. spore-nfs
# serves cached tokens as the real file (Direct Play) and uncached tokens as the
# on-disk stub (forces transcode, lazy-adds only on a real play). Defined before
# _start_scheduler() since the scheduler primes it at boot.
_spore_status: "dict[str, tuple[bool, int]]" = {}
_spore_status_lock = threading.Lock()
_spore_status_ready = threading.Event()


# A title is "cached" (serve the real file) when its torrent is already in the
# TorBox account and ready to stream. Deriving this from the mylist (~20 paged
# calls, cached) instead of a per-hash checkcached (one call per 100 items, i.e.
# ~1000+ calls over a 100k-item library) keeps the sweep to a few seconds, and is
# the right semantic: a torrent already in the account has a CDN URL ready, so
# serving its real bytes needs no scan-time add. Titles not (yet) in the account
# stay stubs and lazy-add on a real play.
_SPORE_READY_STATES = {"cached", "completed"}


def _refresh_spore_status() -> None:
    import time as _t
    t0 = _t.monotonic()
    try:
        items = db.get_virtual_item_spore_index()
    except Exception as exc:
        log.warning("spore-nfs status: db error: %s", exc)
        return
    by_hash: "dict[str, list[dict]]" = {}
    newmap: "dict[str, tuple[bool, int]]" = {}
    for it in items:
        h = (it.get("info_hash") or "").lower()
        token = it["token"]
        newmap[token] = (False, 0)
        if h:
            by_hash.setdefault(h, []).append(it)
    try:
        # Page the whole account so cached titles beyond the recent hot-path
        # window are seen, while discarding each response page after projection.
        torrents = torbox.iter_torrents(
            max_pages=int(_os.environ.get("SPORE_MYLIST_MAX_PAGES", "500") or "500"))
        for torrent in torrents:
            h = (torrent.get("hash") or "").lower()
            hash_items = by_hash.get(h)
            if not hash_items or (torrent.get("download_state") or "").lower() not in _SPORE_READY_STATES:
                continue
            for item in hash_items:
                size = strm_generator.spore_item_size(torrent, item)
                if size > 0:
                    token = item["token"]
                    newmap[token] = (True, size)
    except Exception as exc:
        log.warning("spore-nfs status: mylist error: %s", exc)
        return
    with _spore_status_lock:
        _spore_status.clear()
        _spore_status.update(newmap)
        _spore_status_ready.set()
    cached_n = sum(1 for c, _ in newmap.values() if c)
    log.info("spore-nfs status refreshed: %d items, %d cached (%.1fs)",
             len(newmap), cached_n, _t.monotonic() - t0)


def _spore_status_for(token: str):
    with _spore_status_lock:
        return _spore_status.get(token)


def _spore_mark_cached(token: str) -> None:
    """Event-driven flip: a token that just materialized on a real play is now in
    the TorBox account, so mark it cached immediately (with real size) instead of
    waiting for the next sweep. spore-nfs then serves the real file, and Plex is
    poked to re-analyze that one title so it Direct Plays. No-op once cached, so it
    is cheap even if reached repeatedly."""
    st = _spore_status_for(token)
    if st and st[0]:
        return
    try:
        item = db.get_virtual_item(token)
        if not item or not item.get("info_hash"):
            return
        h = item["info_hash"].lower()
        entry = torbox.check_cached_files([h]).get(h)
        if not entry:
            return
        size = strm_generator.spore_item_size(entry, item)
        if size <= 0:
            return
        with _spore_status_lock:
            cur = _spore_status.get(token)
            if cur and cur[0]:
                return
            _spore_status[token] = (True, size)
        log.info("spore-nfs: token=%s flipped stub->cached on play (size=%d)", token, size)
        _spore_plex_rescan(item)
    except Exception as exc:
        log.debug("spore-nfs mark-cached failed for %s: %s", token, exc)


def _spore_plex_rescan(item: dict) -> None:
    """Queue a targeted Plex scan of this title's folder after a stub->cached flip.

    It goes through media_servers.mark, the path every other Mycelium scan takes,
    so the host consumer's folder guard (Onyx #473) decides whether the scan is
    safe. A direct refresh of the NFS folder bypassed that guard, and a folder
    scan can trash attached NFS parts. Plex may therefore find the NFS file later
    or not at all; the stub keeps playing through /spore-stream either way."""
    strm_path = item.get("strm_path")
    if not strm_path:
        return
    try:
        import media_servers
        media_servers.mark(strm_path)
        log.debug("spore-nfs: queued guarded Plex scan for %s", strm_path)
    except Exception as exc:
        log.debug("spore-nfs: Plex scan enqueue failed: %s", exc)


# Bounded flip pipeline. /spore-stream fires on every read (and the preload hits
# it in bulk), so spawning a thread per hit piled up thousands of blocking TorBox/
# Plex calls and hung mycelium. Instead enqueue tokens (deduped) onto a bounded
# queue drained by ONE worker: at most one flip runs at a time, bursts are capped,
# and anything dropped is caught by the next cache-status sweep.
import queue as _queue
_spore_flip_q: "_queue.Queue" = _queue.Queue(maxsize=4096)
_spore_flip_seen: set = set()
_spore_flip_lock = threading.Lock()


def _enqueue_flip(token: str) -> None:
    st = _spore_status_for(token)
    if st and st[0]:
        return  # already cached -> nothing to do
    with _spore_flip_lock:
        if token in _spore_flip_seen:
            return
        if len(_spore_flip_seen) > 100000:
            _spore_flip_seen.clear()
        _spore_flip_seen.add(token)
    try:
        _spore_flip_q.put_nowait(token)
    except _queue.Full:
        # Queue saturated: drop (the sweep will pick it up) and allow a later retry.
        with _spore_flip_lock:
            _spore_flip_seen.discard(token)


def _spore_flip_worker() -> None:
    import time as _t
    while True:
        token = _spore_flip_q.get()
        try:
            while playback_guard.defer("spore_flip"):
                _t.sleep(30)
            _spore_mark_cached(token)
        except Exception as exc:
            log.debug("spore flip worker: %s", exc)
        finally:
            _spore_flip_q.task_done()


def _resume_scheduled_jobs(scheduler, *, now=None):
    """Spread six-hour jobs into fixed slots that survive scheduler restarts."""
    from datetime import datetime, timedelta, timezone

    now = now or datetime.now(timezone.utc)
    jobs = scheduler.get_jobs()
    six_hour_ids = sorted(
        job.id for job in jobs
        if job.next_run_time is None
        and getattr(job.trigger, "interval", None) == timedelta(hours=6)
    )
    slots = {job_id: index * 2 for index, job_id in enumerate(six_hour_ids)}
    base = datetime.fromtimestamp(int(now.timestamp()) // 21600 * 21600, timezone.utc)
    resumed = 0
    for job in jobs:
        if job.next_run_time is None:
            try:
                if job.id in slots:
                    next_run = base + timedelta(minutes=slots[job.id])
                    if next_run <= now:
                        next_run += timedelta(hours=6)
                    scheduler.modify_job(job.id, next_run_time=next_run)
                else:
                    scheduler.resume_job(job.id)
                resumed += 1
            except Exception as exc:
                log.warning("resume_job(%s) failed: %s", job.id, exc)
    return resumed


def _start_scheduler() -> BackgroundScheduler:
    maintenance.initialize()
    scheduler = BackgroundScheduler(
        daemon=True,
        job_defaults={"coalesce": True, "max_instances": 1},
    )

    if MONITOR_INTERVAL_HOURS > 0:
        scheduler.add_job(
            monitor.refresh_monitored_series,
            trigger="interval", hours=MONITOR_INTERVAL_HOURS,
            id="series_monitor", next_run_time=None,
        )
        log.info("Scheduled series metadata refresh every %dh", MONITOR_INTERVAL_HOURS)

    if WANTED_EPISODE_INTERVAL_MINUTES > 0:
        scheduler.add_job(
            monitor.search_wanted_episodes,
            trigger="interval", minutes=WANTED_EPISODE_INTERVAL_MINUTES,
            id="wanted_episode_search", next_run_time=None,
        )
        log.info("Scheduled wanted episode search every %dm",
                 WANTED_EPISODE_INTERVAL_MINUTES)

    if WANTED_FRESH_INTERVAL_MINUTES > 0:
        scheduler.add_job(
            lambda: monitor.search_wanted_episodes(fresh_only=True),
            trigger="interval", minutes=WANTED_FRESH_INTERVAL_MINUTES,
            id="wanted_fresh_search", next_run_time=None,
        )
        log.info("Scheduled fresh-release episode search every %dm",
                 WANTED_FRESH_INTERVAL_MINUTES)

    if cfg.IDENTITY_REPAIR_INTERVAL_HOURS > 0:
        scheduler.add_job(
            lambda: identity_repair.run(batch=cfg.IDENTITY_REPAIR_BATCH),
            trigger="interval", hours=cfg.IDENTITY_REPAIR_INTERVAL_HOURS,
            id="identity_repair", next_run_time=None,
        )
        log.info("Scheduled identity repair every %dh",
                 cfg.IDENTITY_REPAIR_INTERVAL_HOURS)

    import seerr as _seerr
    if MOVIE_SYNC_INTERVAL_MINUTES > 0 and _seerr.is_configured():
        scheduler.add_job(
            monitor.sync_movies,
            trigger="interval", minutes=MOVIE_SYNC_INTERVAL_MINUTES,
            id="movie_sync", next_run_time=None,
        )
        scheduler.add_job(
            monitor.sync_series,
            trigger="interval", minutes=MOVIE_SYNC_INTERVAL_MINUTES,
            id="series_sync", next_run_time=None,
        )
        log.info("Scheduled Seerr movie+series sync every %dm", MOVIE_SYNC_INTERVAL_MINUTES)
    elif MOVIE_SYNC_INTERVAL_MINUTES > 0:
        log.info("Seerr sync skipped  -  SEERR_URL not configured (using SPA discovery instead)")

    if STRM_GENERATOR_INTERVAL_HOURS > 0:
        scheduler.add_job(
            strm_generator.run_and_refresh,
            trigger="interval", hours=STRM_GENERATOR_INTERVAL_HOURS,
            id="strm_generator", next_run_time=None,
        )
        log.info("Scheduled strm generator every %dh", STRM_GENERATOR_INTERVAL_HOURS)

    if CLEANUP_INTERVAL_HOURS > 0:
        scheduler.add_job(
            cleanup.run_cleanup,
            trigger="interval", hours=CLEANUP_INTERVAL_HOURS,
            id="strm_cleanup", next_run_time=None,
        )
        log.info("Scheduled strm cleanup every %dh", CLEANUP_INTERVAL_HOURS)

    if CATBOX_MODE:
        scheduler.add_job(
            lambda: maintenance.run("repair_strms", strm_generator.repair_expired_strms,
                                    source="scheduled"),
            trigger="interval", hours=6,
            id="strm_repair", next_run_time=None,
        )
        log.info("Scheduled automatic .strm repair every 6h")

    if CATBOX_MODE and CATBOX_GC_INTERVAL_MINUTES > 0:
        scheduler.add_job(
            catbox.release_idle,
            trigger="interval", minutes=CATBOX_GC_INTERVAL_MINUTES,
            id="catbox_gc", next_run_time=None,
        )
        log.info("Scheduled Catbox GC every %dm (idle threshold %dm)",
                 CATBOX_GC_INTERVAL_MINUTES, cfg.CATBOX_IDLE_MINUTES)

        # Needs the clean-up above: that is what lets a title go again.
        if cfg.SPORE_ENABLED:
            import keep_ready
            scheduler.add_job(
                keep_ready.run_once,
                trigger="interval", minutes=keep_ready.INTERVAL_MINUTES,
                id="keep_ready", next_run_time=None,
                max_instances=1, coalesce=True,
            )
            log.info("Scheduled keep-ready every %dm (does nothing unless KEEP_READY_ENABLED)",
                     keep_ready.INTERVAL_MINUTES)

    if BACKUP_INTERVAL_HOURS > 0:
        scheduler.add_job(
            backup.run,
            trigger="interval", hours=BACKUP_INTERVAL_HOURS,
            id="db_backup", next_run_time=None,
        )
        log.info("Scheduled DB backup every %dh", BACKUP_INTERVAL_HOURS)

    if RETRY_QUEUE_INTERVAL_MINUTES > 0:
        scheduler.add_job(
            retry_queue.run_due,
            trigger="interval", minutes=RETRY_QUEUE_INTERVAL_MINUTES,
            id="retry_queue", next_run_time=None,
        )
        log.info("Scheduled retry queue every %dm", RETRY_QUEUE_INTERVAL_MINUTES)

    # Probe CDN files for Plex stubs that have no track info yet (duration, audio, subs).
    # APScheduler already runs jobs in its executor. Keep the function attached
    # to the job so max_instances can prevent overlapping probe passes.
    # build_fsh=False: only ffprobe, no 32MB download per file.
    if cfg.SPORE_ENABLED:
        scheduler.add_job(
            strm_generator.probe_pending_stubs,
            trigger="interval", minutes=30,
            id="probe_pending_stubs",
            next_run_time=None, max_instances=1, coalesce=True,
        )
        log.info("Scheduled probe_pending_stubs every 30m")

        # Refresh the cached/uncached status map so spore-nfs can serve cached
        # titles as real files (Direct Play) and uncached ones as stubs. Primed
        # once at startup in a thread so a long checkcached sweep never blocks boot.
        _spore_refresh_min = int(_os.environ.get("SPORE_CACHE_REFRESH_MIN", "15") or "15")
        scheduler.add_job(
            _refresh_spore_status,
            trigger="interval", minutes=_spore_refresh_min,
            id="spore_status", next_run_time=None,
        )
        threading.Thread(target=_refresh_spore_status, name="spore-status-init",
                         daemon=True).start()
        # Single drain worker for the bounded flip queue.
        threading.Thread(target=_spore_flip_worker, name="spore-flip-worker",
                         daemon=True).start()
        log.info("Scheduled spore-nfs cache-status refresh every %dm", _spore_refresh_min)

        if enrichment.enabled():
            enrichment_safe = enrichment.initialize()
            scheduler.add_job(
                enrichment.poll_plex_sessions,
                trigger="interval", seconds=cfg.ENRICHMENT_SESSION_POLL_SECONDS,
                id="media_enrichment_sessions", next_run_time=None,
                max_instances=1, coalesce=True,
            )
            scheduler.add_job(
                enrichment.run_once,
                trigger="interval", minutes=cfg.ENRICHMENT_INTERVAL_MINUTES,
                id="media_enrichment", next_run_time=None,
                max_instances=1, coalesce=True,
            )
            if not enrichment_safe:
                log.critical(
                    "Media enrichment starts fail-closed until Plex safety "
                    "initialization succeeds"
                )
            log.info(
                "Scheduled media enrichment session poll every %ds and worker "
                "every %dm (season cap=%d, next=%d, worker_safe=%s)",
                cfg.ENRICHMENT_SESSION_POLL_SECONDS,
                cfg.ENRICHMENT_INTERVAL_MINUTES, cfg.ENRICHMENT_SEASON_CAP,
                cfg.ENRICHMENT_NEXT_SEASON_EPISODES, enrichment_safe,
            )

    if not LITE_MODE:
        if AUTO_UPGRADE_ENABLED and AUTO_UPGRADE_INTERVAL_HOURS > 0:
            scheduler.add_job(
                upgrader.run_auto_upgrade,
                trigger="interval", hours=AUTO_UPGRADE_INTERVAL_HOURS,
                id="auto_upgrade", next_run_time=None,
            )
            log.info("Scheduled auto-upgrade every %dh", AUTO_UPGRADE_INTERVAL_HOURS)

        if SEASON_PACK_CONSOLIDATION_ENABLED and SEASON_PACK_CHECK_INTERVAL_HOURS > 0:
            scheduler.add_job(
                upgrader.run_pack_consolidation,
                trigger="interval", hours=SEASON_PACK_CHECK_INTERVAL_HOURS,
                id="pack_consolidation", next_run_time=None,
            )
            log.info("Scheduled season-pack consolidation every %dh", SEASON_PACK_CHECK_INTERVAL_HOURS)

        if getattr(cfg, "WANTED_RECHECK_INTERVAL_HOURS", 0) > 0:
            scheduler.add_job(
                upgrader.recheck_wanted,
                trigger="interval", hours=cfg.WANTED_RECHECK_INTERVAL_HOURS,
                id="wanted_recheck", next_run_time=None,
            )
            log.info("Scheduled wanted-movie recheck every %dh", cfg.WANTED_RECHECK_INTERVAL_HOURS)

        _auto_add_total = (
            TRENDING_PRECACHE_COUNT
            + getattr(cfg, "TRENDING_TV_COUNT", 0)
            + getattr(cfg, "POPULAR_MOVIE_COUNT", 0)
            + getattr(cfg, "POPULAR_TV_COUNT", 0)
            + getattr(cfg, "NETFLIX_NL_TOP_COUNT", 0)
            + getattr(cfg, "PRIME_NL_TOP_COUNT", 0)
            + getattr(cfg, "DISNEY_NL_TOP_COUNT", 0)
        )
        if _auto_add_total > 0 and TRENDING_CHECK_INTERVAL_HOURS > 0:
            scheduler.add_job(
                trending.run,
                trigger="interval", hours=TRENDING_CHECK_INTERVAL_HOURS,
                id="trending_precache", next_run_time=None,
            )
            log.info("Scheduled auto-add every %dh (total slots: %d)",
                     TRENDING_CHECK_INTERVAL_HOURS, _auto_add_total)

        if AUTO_APPROVE_INTERVAL_HOURS > 0:
            scheduler.add_job(
                auto_approve.run,
                trigger="interval", hours=AUTO_APPROVE_INTERVAL_HOURS,
                id="auto_approve", next_run_time=None,
            )
            log.info("Scheduled auto-approve (genres + favorite actors) every %dh",
                     AUTO_APPROVE_INTERVAL_HOURS)

        if CONTINUE_WATCHING_INTERVAL_MINUTES > 0:
            scheduler.add_job(
                continue_watching.prioritize_next_episodes,
                trigger="interval", minutes=CONTINUE_WATCHING_INTERVAL_MINUTES,
                id="continue_watching", next_run_time=None,
            )
            log.info("Scheduled continue-watching priority every %dm", CONTINUE_WATCHING_INTERVAL_MINUTES)

        if MERGE_VERSIONS_INTERVAL_HOURS > 0:
            scheduler.add_job(
                jellyfin.merge_duplicate_versions,
                trigger="interval", hours=MERGE_VERSIONS_INTERVAL_HOURS,
                id="merge_versions", next_run_time=None,
            )
            log.info("Scheduled MergeVersions every %dh", MERGE_VERSIONS_INTERVAL_HOURS)

    if QUOTA_CHECK_INTERVAL_HOURS > 0:
        scheduler.add_job(
            lambda: torbox.check_quota_and_warn(QUOTA_WARN_TORRENT_COUNT, QUOTA_WARN_SIZE_GB),
            trigger="interval", hours=QUOTA_CHECK_INTERVAL_HOURS,
            id="quota_warn", next_run_time=None,
        )
        log.info("Scheduled TorBox quota check every %dh", QUOTA_CHECK_INTERVAL_HOURS)

    if cfg.EPISODE_HYGIENE_INTERVAL_HOURS > 0:
        from episode_hygiene import run as _episode_hygiene

        scheduler.add_job(
            _episode_hygiene, trigger="interval",
            hours=cfg.EPISODE_HYGIENE_INTERVAL_HOURS,
            id="episode_hygiene", next_run_time=None, max_instances=1,
        )
        log.info("Scheduled episode hygiene every %dh", cfg.EPISODE_HYGIENE_INTERVAL_HOURS)

    def _zilean_native_sync():
        if _settings_mod.get("ZILEAN_MODE", cfg.ZILEAN_MODE) != "native":
            return
        import zilean_index
        zilean_index.sync()

    scheduler.add_job(_zilean_native_sync, trigger="interval", hours=6,
                       id="zilean_native_sync", next_run_time=None, max_instances=1)
    log.info("Scheduled Zilean native index sync every 6h (no-op unless ZILEAN_MODE=native)")

    # Watchdogs + maintenance
    scheduler.add_job(watchdog.deadman_check, trigger="interval", hours=2,
                       id="deadman", next_run_time=None, max_instances=1)
    scheduler.add_job(watchdog.disk_check, trigger="interval", hours=1,
                       id="disk_check", next_run_time=None, max_instances=1)
    # Aggressive pruning so volatile tables don't grow unbounded between scrapes.
    scheduler.add_job(lambda: db.prune_old(14), trigger="interval", hours=6,
                       id="prune_old", next_run_time=None, max_instances=1)
    scheduler.add_job(lambda: db.prune_webhook_events(24), trigger="interval", hours=6,
                       id="prune_webhooks", next_run_time=None, max_instances=1)
    scheduler.add_job(db.vacuum, trigger="interval", hours=24 * 7,
                       id="vacuum", next_run_time=None, max_instances=1)
    log.info("Scheduled watchdogs: deadman/2h, disk/1h, prune/24h, vacuum/weekly")

    # Apply max_instances=1 to all overlap-sensitive jobs already added
    for jid in ("strm_generator", "strm_cleanup", "series_monitor",
                 "wanted_episode_search", "wanted_fresh_search", "movie_sync",
                 "identity_repair",
                 "retry_queue", "auto_upgrade", "pack_consolidation",
                 "trending_precache", "continue_watching", "db_backup",
                 "catbox_gc", "merge_versions", "quota_warn",
                 "media_enrichment", "media_enrichment_sessions"):
        try:
            scheduler.modify_job(jid, max_instances=1)
        except Exception as exc:
            # Job may not exist if a feature is disabled  -  that's expected.
            log.debug("modify_job(%s): %s", jid, exc)

    scheduler.start()
    # Jobs registered with next_run_time=None are paused until resumed.
    _resumed = _resume_scheduled_jobs(scheduler)
    log.info("Resumed %d paused scheduler job(s)", _resumed)
    return scheduler


scheduler = _start_scheduler()
if not LITE_MODE:
    plugin_loader.register_jobs(scheduler)

# Fast-start cache in dedicated subdir so media root stays clean
_fsh_cache_dir = cfg.SPORE_MEDIA_PATH + "/.fsh"
try:
    import mp4_faststart
    mp4_faststart.init(_fsh_cache_dir)
    spore_readthrough.init()
    log.info("MP4 fast-start cache dir: %s", _fsh_cache_dir)
    log.info("Spore read-through cache: %s", spore_readthrough.status())
except Exception as _fsh_exc:
    log.warning("MP4 fast-start init failed: %s", _fsh_exc)

if CATCHUP_ENABLED:
    catchup.schedule()

def _backfill_tmdb_ids() -> None:
    """Resolve tmdb_id for requests that only have imdb_id (e.g. Seerr imports)."""
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT id, imdb_id, media_type FROM requests WHERE tmdb_id IS NULL AND imdb_id IS NOT NULL"
        ).fetchall()
    if not rows:
        return
    log.info("Backfilling tmdb_id for %d requests", len(rows))
    filled = 0
    for row in rows:
        kind = "tv" if row["media_type"] == "tv" else "movie"
        data = tmdb._get(f"/find/{row['imdb_id']}", params={"external_source": "imdb_id"})
        if not data:
            continue
        results = data.get(f"{kind}_results") or []
        if not results:
            other = "movie" if kind == "tv" else "tv"
            results = data.get(f"{other}_results") or []
        if results:
            tid = results[0].get("id")
            if tid:
                with db._connect() as conn:
                    conn.execute("UPDATE requests SET tmdb_id = ? WHERE id = ?", (tid, row["id"]))
                    conn.commit()
                filled += 1
    log.info("Backfilled tmdb_id for %d/%d requests", filled, len(rows))


# Kick off initial movie sync + strm scan ~10s after startup so /health
# answers fast on cold start and the scheduler isn't elbow-to-elbow with
# the wizard's first request.
def _delayed(seconds: float, target, name: str) -> None:
    def _run():
        import time as _t
        _t.sleep(seconds)
        try:
            target()
        except Exception:
            log.exception("startup task %s failed", name)
    threading.Thread(target=_run, name=name, daemon=True).start()


_delayed(15.0, monitor.sync_movies, "movie-sync-init")
_delayed(20.0, monitor.sync_series, "series-sync-init")
_delayed(30.0, strm_generator.run_and_refresh, "strm-init")
_delayed(60.0, library_sync.resolve_unknowns, "resolve-unknowns-init")
_delayed(90.0, library_sync.import_series_to_monitored, "series-monitored-init")
_delayed(
    120.0,
    lambda: nfo_generator.generate_all(lookup_missing=False),
    "nfo-init",
)
# New media fetches its own artwork and episode metadata during creation. Keep
# the all-library image/backfill pass behind the explicit admin repair action;
# running it after every restart walks thousands of folders and competes with
# playback/search for several minutes.
_delayed(180.0, nfo_generator.repair_tvshow_titles, "nfo-repair")
_delayed(45.0, _backfill_tmdb_ids, "tmdb-id-backfill")


# ── Auth ──────────────────────────────────────────────────────────────────────

def _effective_webhook_secret() -> str:
    """Return the active webhook secret: env var takes priority, else auto-generated."""
    return WEBHOOK_SECRET or _settings_mod.get("WEBHOOK_SECRET_AUTO", "")


def _check_auth() -> None:
    secret = _effective_webhook_secret()
    if not secret:
        return
    presented = [request.headers.get("X-Webhook-Secret")]
    # Seerr's webhook agent can send exactly one credential: its "Authorization
    # Header" setting, verbatim. Accept it raw or as "Bearer <secret>".
    authorization = request.headers.get("Authorization")
    if authorization:
        presented.append(authorization)
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer":
            presented.append(token.strip())
    # Constant-time compare to avoid leaking the secret one character at a time
    # via response-time side-channels. Compare bytes: compare_digest raises on a
    # non-ASCII str, which would turn a garbage credential into a 500.
    expected = secret.encode()
    if not any(hmac.compare_digest(p.encode(), expected) for p in presented if p):
        log.warning("Rejected webhook with bad/missing secret from %s", request.remote_addr)
        abort(401)


def _check_torbox_auth() -> None:
    """Optional auth for the TorBox completion-notification endpoint.

    If TORBOX_WEBHOOK_SECRET is set, the caller must present it via the
    X-Webhook-Secret header. Empty secret preserves the legacy unauthenticated
    behaviour."""
    if not TORBOX_WEBHOOK_SECRET:
        return
    provided = request.headers.get("X-Webhook-Secret") or request.args.get("secret") or ""
    if not hmac.compare_digest(provided, TORBOX_WEBHOOK_SECRET):
        log.warning("Rejected torbox-webhook with bad/missing secret from %s",
                    request.remote_addr)
        abort(401)


# ── Webhook ───────────────────────────────────────────────────────────────────

@app.get("/health")
def health_simple():
    """Liveness plus cgroup pressure signal used by Docker HEALTHCHECK."""
    try:
        db.get_recent(1)
    except Exception as exc:
        return jsonify(status="degraded", failures=[f"db: {exc}"]), 503

    memory = None
    try:
        current = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        maximum_text = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        maximum = int(maximum_text) if maximum_text != "max" else 0
        ratio = current / maximum if maximum else 0.0
        memory = {"current": current, "max": maximum, "ratio": round(ratio, 4)}
        fail_ratio = float(_os.environ.get("MEMORY_HEALTH_FAIL_RATIO", "0.95") or "0.95")
        if maximum and ratio >= fail_ratio:
            return jsonify(status="degraded", failures=["cgroup memory pressure"],
                           memory=memory), 503
    except (OSError, ValueError):
        pass
    cache_state = spore_readthrough.status()
    cache_state.pop("path", None)
    return jsonify(status="ok", memory=memory, spore_read_cache=cache_state)


@app.get("/metrics")
def metrics_export():
    """Prometheus scrape endpoint. Requires admin session or X-Metrics-Token header."""
    if METRICS_TOKEN:
        provided = request.headers.get("X-Metrics-Token") or request.args.get("metrics_token")
        if not provided or not hmac.compare_digest(provided, METRICS_TOKEN):
            abort(401)
    elif not auth.is_admin():
        abort(401)
    import metrics_prom
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
    metrics_prom.refresh_gauges()
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


@app.get("/healthz")
def health_deep():
    """Real readiness probe. Returns 503 if DB unreachable OR both scrapers down."""
    import health_cache
    status = "ok"
    failures = []
    try:
        db.get_recent(1)
    except Exception as exc:
        status = "down"
        failures.append(f"db: {exc}")
    zilean_ok = health_cache.is_up("zilean")
    torrentio_ok = health_cache.is_up("torrentio")
    if not zilean_ok and not torrentio_ok:
        status = "down"
        failures.append("no scraper reachable")
    code = 200 if status == "ok" else 503
    return jsonify(status=status, failures=failures,
                    zilean=zilean_ok, torrentio=torrentio_ok), code


def _discord_integration_auth_error(exc: discord_integration.IntegrationAuthError):
    return jsonify(error=str(exc)), exc.status_code


@app.get("/health/discord/v1/summary")
def discord_integration_summary():
    """Sanitized operational snapshot for the internal Onyx Discord bot."""
    try:
        discord_integration.authorize(request.headers.get("Authorization"))
    except discord_integration.IntegrationAuthError as exc:
        return _discord_integration_auth_error(exc)
    return jsonify(discord_integration.get_summary(APP_VERSION))


@app.get("/health/discord/v1/events")
def discord_integration_events():
    """Cursor-based, sanitized Mycelium activity for Discord feeds."""
    try:
        discord_integration.authorize(request.headers.get("Authorization"))
    except discord_integration.IntegrationAuthError as exc:
        return _discord_integration_auth_error(exc)
    try:
        after_id = int(request.args.get("after_id", "0"))
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        return jsonify(error="after_id and limit must be integers"), 400
    return jsonify(discord_integration.get_events(after_id=after_id, limit=limit))


@app.post("/webhook")
@_csrf.exempt
def webhook():
    _check_auth()
    payload = request.get_json(silent=True) or {}
    log.info("Received webhook: notification_type=%s subject=%s",
             payload.get("notification_type"), payload.get("subject"))
    try:
        media_request = parse(payload)
    except IgnoreEvent as exc:
        log.info("Ignoring event: %s", exc)
        return jsonify(status="ignored", reason=str(exc))
    except WebhookError as exc:
        log.error("Bad webhook payload: %s", exc)
        return jsonify(status="error", error=str(exc)), 400

    # Idempotency: dedup by imdb_id + media_type + seasons within DB
    dedup_key = f"{media_request.imdb_id}:{media_request.media_type}:{','.join(map(str, media_request.seasons))}"
    if db.webhook_seen(dedup_key):
        log.info("Webhook duplicate ignored: %s", dedup_key)
        return jsonify(status="duplicate", imdb_id=media_request.imdb_id), 200

    thread = threading.Thread(
        target=processor.process,
        args=(media_request,),
        name=f"process-{media_request.imdb_id}",
        daemon=True,
    )
    thread.start()
    return jsonify(status="accepted", imdb_id=media_request.imdb_id, title=media_request.title), 202


@app.post("/torbox-webhook")
@_csrf.exempt
def torbox_webhook():
    """Endpoint for TorBox to push completion notifications.
    Triggers strm_generator to catch the newly-ready torrent."""
    _check_torbox_auth()
    payload = request.get_json(silent=True) or {}
    log.info("TorBox webhook: %s", payload)
    threading.Thread(target=strm_generator.run_and_refresh, name="torbox-push", daemon=True).start()
    return jsonify(status="ok")


# ── Dashboard ─────────────────────────────────────────────────────────────────

@app.get("/admin")
def ui_dashboard():
    import settings as _settings
    if not _settings.get("SETUP_COMPLETE", False):
        return redirect(url_for("setup_wizard"))
    if not auth.is_admin():
        return redirect(url_for("login_view", next="/admin"))
    return render_template(
        "ui.html",
        repair_items=db.get_repair_items(200),
        last_cleanup=db.get_last_cleanup_run(),
        activity=db.get_activity(50),
        config=cfg,
        app_version=APP_VERSION,
        releases=RELEASES,
    )


@app.get("/ui")
def ui_redirect():
    return redirect("/admin", code=301)


# ── Setup wizard ──────────────────────────────────────────────────────────────

@app.get("/setup")
def setup_wizard():
    import settings as _settings
    # First run: no users yet - always allow
    if db.user_count() == 0:
        return render_template("setup.html")
    # After first run: require admin login
    if not auth.is_admin():
        return redirect(url_for("login_view", next="/setup?rerun=1"))
    if _settings.get("SETUP_COMPLETE", False) and request.args.get("rerun") != "1":
        return redirect(url_for("ui_dashboard"))
    return render_template("setup.html")


@app.post("/setup/skip")
@limiter.limit("10 per minute")
def setup_skip():
    if db.user_count() > 0 and not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    import settings as _settings
    _settings.set("SETUP_COMPLETE", True)
    return jsonify(ok=True)


# Keys the unauthenticated /setup/save endpoint is allowed to write. Auth-
# related keys (AUTH_*, OIDC_*, TRUSTED_PROXY_*, *_SECRET) are excluded:
# without this whitelist, an attacker reaching /setup before the first admin
# is created can set AUTH_PASSWORD_HASH to a value they control and lock the
# instance to themselves. Keep in sync with the IDs in templates/setup.html.
_SETUP_ALLOWED_KEYS = frozenset({
    "LITE_MODE",
    "TORBOX_API_KEY", "TORBOX_BASE_URL",
    "JELLYFIN_URL", "JELLYFIN_API_KEY",
    "SEERR_URL", "SEERR_API_KEY",
    "TMDB_API_KEY",
    "QUALITY_PREFERENCE", "ALLOW_4K", "EXCLUDE_REMUX", "EXCLUDE_BLURAY",
    "EXCLUDE_CAM", "STRICT_NO_CAM", "PREFER_WEBDL", "PREFER_HEVC",
    "MIN_SEEDERS", "MAX_SIZE_GB",
    "AUDIO_LANGUAGE_PREFERENCE", "EXCLUDE_LANGUAGES",
    "CATBOX_MODE", "CATBOX_HOST", "CATBOX_IDLE_MINUTES",
    "CATBOX_GC_INTERVAL_MINUTES", "CATBOX_LAZY_ADD", "CATBOX_PRELOAD",
    "DISCORD_WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "NOTIFY_ON_SUCCESS", "NOTIFY_ON_FAILURE",
    "TRAKT_CLIENT_ID", "TRAKT_CLIENT_SECRET",
    "OPENSUBTITLES_API_KEY", "OPENSUBTITLES_LANGUAGES",
    "ZILEAN_URL", "ZILEAN_ENABLED",
    "RADARR_URL", "RADARR_API_KEY",
    "SONARR_URL", "SONARR_API_KEY",
})


@app.post("/setup/create-admin")
@_csrf.exempt
@limiter.limit("5 per minute; 20 per hour")
def setup_create_admin():
    """Create the first admin account. Only callable when the users table is
    empty; subsequent admin creation goes through the regular /ui/api/users
    routes guarded by require_role('admin')."""
    if db.user_count() > 0:
        return jsonify(error="admin already exists"), 409
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    if not username or len(username) > 64:
        return jsonify(error="username required (max 64 chars)"), 400
    if len(password) < 8:
        return jsonify(error="password must be at least 8 characters"), 400
    try:
        uid = auth.create_user_account(username, password, role="admin",
                                       auto_approve=True)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    # Log the new admin in so the wizard can proceed without a second round-trip.
    from flask import session as _session
    _session["user"] = username
    _session["user_id"] = uid
    _session["role"] = "admin"
    log.info("Setup: created first admin account %r (id=%d)", username, uid)
    return jsonify(ok=True, user_id=uid)


@app.post("/setup/save")
@limiter.limit("10 per minute")
def setup_save():
    # Anonymous access is only allowed during the first-run window AND only
    # for whitelisted keys. The first admin must be created via
    # /setup/create-admin before any settings write that touches auth.
    first_run = (db.user_count() == 0)
    if not first_run and not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    import settings as _settings
    saved = 0
    rejected = []
    for key, value in request.form.items():
        if key not in _SETUP_ALLOWED_KEYS:
            rejected.append(key)
            continue
        try:
            # Treat empty strings as "clear override"
            if value == "":
                _settings.set(key, None)
            elif key in _settings._BOOL_KEYS:
                _settings.set(key, str(value).lower() in ("1", "true", "yes", "on"))
            else:
                _settings.set(key, value)
            saved += 1
        except ValueError as exc:
            log.warning("setup_save: rejected invalid value for %s: %s", key, exc)
    if rejected:
        log.warning("Setup wizard rejected non-whitelisted keys: %s",
                    ", ".join(sorted(rejected)))
        return jsonify(error="non-whitelisted keys rejected",
                       rejected=sorted(rejected)), 400
    _settings.set("SETUP_COMPLETE", True)
    log.info("Setup wizard saved %d settings", saved)
    return jsonify(ok=True, saved=saved)


@app.post("/setup/test/<kind>")
@limiter.limit("20 per minute")
def setup_test(kind: str):
    """Test a single integration using values posted from the wizard form.

    Only reachable without an admin session while the setup wizard itself is
    still incomplete - once SETUP_COMPLETE is set this is a real admin-only
    action (it makes the server issue requests to an attacker-chosen host),
    independent of auth.is_admin()'s "auth disabled = full access" shortcut."""
    import settings as _settings
    if _settings.get("SETUP_COMPLETE", False) and not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    f = request.form
    try:
        if kind == "torbox":
            api_key = (f.get("TORBOX_API_KEY") or "").strip()
            base = (f.get("TORBOX_BASE_URL") or cfg.TORBOX_BASE_URL).rstrip("/")
            if not api_key:
                return jsonify(ok=False, error="API key empty")
            r = __import__("requests").get(
                f"{base}/torrents/mylist",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=8,
            )
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "jellyfin":
            url = (f.get("JELLYFIN_URL") or "").rstrip("/")
            api_key = (f.get("JELLYFIN_API_KEY") or "").strip()
            if not url:
                return jsonify(ok=False, error="URL empty")
            hdr = jellyfin.auth_header(api_key)
            r = __import__("requests").get(f"{url}/System/Info/Public", headers=hdr, timeout=6)
            return jsonify(ok=r.status_code < 400,
                            detail=(r.json() or {}).get("ServerName", "reachable") if r.headers.get("content-type", "").startswith("application/json") else "reachable")

        if kind == "seerr":
            url = (f.get("SEERR_URL") or "").rstrip("/")
            api_key = (f.get("SEERR_API_KEY") or "").strip()
            if not url:
                return jsonify(ok=False, error="URL empty")
            hdr = {"X-Api-Key": api_key} if api_key else {}
            r = __import__("requests").get(f"{url}/api/v1/status", headers=hdr, timeout=6)
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "discord":
            url = (f.get("DISCORD_WEBHOOK_URL") or "").strip()
            if not url:
                return jsonify(ok=False, error="URL empty")
            r = __import__("requests").post(
                url, json={"content": "🧪 Mycelium setup test"}, timeout=6,
            )
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "telegram":
            tok = (f.get("TELEGRAM_BOT_TOKEN") or "").strip()
            chat = (f.get("TELEGRAM_CHAT_ID") or "").strip()
            if not tok or not chat:
                return jsonify(ok=False, error="token or chat empty")
            r = __import__("requests").post(
                f"https://api.telegram.org/bot{tok}/sendMessage",
                json={"chat_id": chat, "text": "🧪 Mycelium setup test"},
                timeout=6,
            )
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "trakt":
            client_id = (f.get("TRAKT_CLIENT_ID") or "").strip()
            if not client_id:
                return jsonify(ok=False, error="Client ID empty")
            r = __import__("requests").get(
                "https://api.trakt.tv/movies/trending",
                headers={"trakt-api-key": client_id, "trakt-api-version": "2"},
                timeout=8,
            )
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "opensubtitles":
            api_key = (f.get("OPENSUBTITLES_API_KEY") or "").strip()
            if not api_key:
                return jsonify(ok=False, error="API key empty")
            r = __import__("requests").get(
                "https://api.opensubtitles.com/api/v1/infos/user",
                headers={"Api-Key": api_key, "Content-Type": "application/json"},
                timeout=8,
            )
            if r.status_code == 200:
                data = r.json().get("data", {})
                remaining = data.get("remaining_downloads", "?")
                return jsonify(ok=True, detail=f"OK  -  {remaining} downloads remaining today")
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "zilean":
            url = (f.get("ZILEAN_URL") or "").rstrip("/")
            if not url:
                return jsonify(ok=False, error="URL empty")
            r = __import__("requests").get(f"{url}/healthcheck", timeout=6)
            return jsonify(ok=r.status_code < 400, detail=f"HTTP {r.status_code}")

        if kind == "radarr":
            url = (f.get("RADARR_URL") or "").rstrip("/")
            api_key = (f.get("RADARR_API_KEY") or "").strip()
            if not url:
                return jsonify(ok=False, error="URL empty")
            r = __import__("requests").get(
                f"{url}/api/v3/system/status",
                headers={"X-Api-Key": api_key} if api_key else {},
                timeout=6,
            )
            if r.status_code < 400:
                version = r.json().get("version", "")
                return jsonify(ok=True, detail=f"Radarr {version}")
            return jsonify(ok=False, detail=f"HTTP {r.status_code}")

        if kind == "sonarr":
            url = (f.get("SONARR_URL") or "").rstrip("/")
            api_key = (f.get("SONARR_API_KEY") or "").strip()
            if not url:
                return jsonify(ok=False, error="URL empty")
            r = __import__("requests").get(
                f"{url}/api/v3/system/status",
                headers={"X-Api-Key": api_key} if api_key else {},
                timeout=6,
            )
            if r.status_code < 400:
                version = r.json().get("version", "")
                return jsonify(ok=True, detail=f"Sonarr {version}")
            return jsonify(ok=False, detail=f"HTTP {r.status_code}")

        return jsonify(ok=False, error="unknown test"), 400
    except Exception as exc:
        return jsonify(ok=False, error=str(exc)[:120])


@app.post("/ui/submit")
def ui_submit():
    if not auth.is_admin():
        abort(403)
    imdb_id = (request.form.get("imdb_id") or "").strip()
    media_type = request.form.get("media_type", "movie")
    seasons_raw = request.form.get("seasons", "1")

    if not re.fullmatch(r"tt\d{6,10}", imdb_id):
        flash("Invalid IMDB ID  -  must be tt followed by 6-10 digits.", "err")
        return redirect(url_for("ui_dashboard"))
    if media_type not in ("movie", "series"):
        flash("Invalid media type.", "err")
        return redirect(url_for("ui_dashboard"))

    seasons = [int(s.strip()) for s in re.split(r"[,\s]+", seasons_raw) if s.strip().isdigit()]
    if media_type == "series" and not seasons:
        seasons = [1]

    display_title = tmdb.display_title(imdb_id, media_type) or imdb_id
    media_request = MediaRequest(
        title=display_title, media_type=media_type, imdb_id=imdb_id, seasons=seasons,
    )
    threading.Thread(target=processor.process, args=(media_request,),
                     name=f"manual-{imdb_id}", daemon=True).start()
    flash(f"Queued: {display_title} ({media_type})", "ok")
    return redirect(url_for("ui_dashboard"))


@app.post("/ui/search-episode")
def ui_search_episode():
    if not auth.is_admin():
        abort(403)
    imdb_id = request.form.get("imdb_id", "")
    title = request.form.get("title", imdb_id)
    season = int(request.form.get("season", 1))
    episode = int(request.form.get("episode", 1))
    threading.Thread(
        target=monitor.search_episode_now,
        args=(imdb_id, title, season, episode),
        name=f"ep-{imdb_id}-s{season}e{episode}", daemon=True,
    ).start()
    flash(f"Searching {title} S{season:02d}E{episode:02d}…", "ok")
    return redirect(url_for("ui_dashboard") + "#wanted")


@app.post("/ui/download-movie")
@auth.require_role("admin")
def ui_download_movie():
    if not auth.is_admin():
        abort(403)
    imdb_id = request.form.get("imdb_id", "")
    display_title = tmdb.display_title(imdb_id, "movie") or imdb_id
    media_request = MediaRequest(
        title=display_title, media_type="movie", imdb_id=imdb_id, seasons=[],
    )
    db.update_media_item_status(imdb_id, "movie", "processing")
    threading.Thread(target=processor.process, args=(media_request,),
                     name=f"movie-{imdb_id}", daemon=True).start()
    flash(f"Download queued for {display_title}", "ok")
    return redirect(url_for("ui_dashboard") + "#movies")


@app.post("/ui/sync-movies")
@auth.require_role("admin")
def ui_sync_movies():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=monitor.sync_movies, name="movie-sync-manual", daemon=True).start()
    flash("Movie sync started", "ok")
    return redirect(url_for("ui_dashboard") + "#movies")


@app.get("/ui/logs")
def ui_logs():
    if not auth.is_admin():
        abort(403)
    return jsonify(lines=log_buffer.get_lines(100))


@app.post("/ui/run-cleanup")
@auth.require_role("admin")
def ui_run_cleanup():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=cleanup.run_cleanup, name="cleanup-manual", daemon=True).start()
    flash("Cleanup scan started  -  check Repair tab for results", "ok")
    return redirect(url_for("ui_dashboard") + "#repair")


@app.post("/ui/repair-all")
@auth.require_role("admin")
def ui_repair_all():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=cleanup.run_cleanup, name="repair-all-manual", daemon=True).start()
    flash("Repair All started  -  check Repair tab for results", "ok")
    return redirect(url_for("ui_dashboard") + "#repair")


@app.post("/ui/refresh-images")
@auth.require_role("admin")
def ui_refresh_images():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=jellyfin.refresh_missing_images, name="jf-images", daemon=True).start()
    flash("Jellyfin image refresh started  -  missing posters will be fetched", "ok")
    return redirect(url_for("ui_dashboard") + "#repair")


@app.post("/ui/merge-series")
@auth.require_role("admin")
def ui_merge_series():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=cleanup.merge_series_duplicates, name="merge-series", daemon=True).start()
    flash("Series merge started  -  duplicate folders will be consolidated", "ok")
    return redirect(url_for("ui_dashboard") + "#repair")


@app.post("/ui/api/repair-tvshow-titles")
@auth.require_role("admin")
def ui_api_repair_tvshow_titles():
    """Rewrite tvshow.nfo files whose title is 'Season XX' instead of the real show name."""
    result = nfo_generator.repair_tvshow_titles()
    return jsonify(**result)


@app.post("/ui/api/fix-imdb-titles")
@auth.require_role("admin")
def ui_api_fix_imdb_titles():
    """Find items whose title is still a raw IMDB code, fetch real title from TMDB,
    rename folders on disk and update DB + strm paths."""
    result = strm_generator.fix_imdb_titles()
    return jsonify(**result)


@app.post("/ui/generate-nfos")
@auth.require_role("admin")
def ui_generate_nfos():
    if not auth.is_admin():
        abort(403)
    def _run():
        nfo_generator.generate_all()
        nfo_generator.fetch_local_images()
    threading.Thread(target=_run, name="nfo-manual", daemon=True).start()
    flash("NFO + image download started  -  Jellyfin will pick up metadata on next scan", "ok")
    return redirect(url_for("ui_dashboard") + "#repair")


@app.post("/api/run-cleanup")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def api_run_cleanup():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    threading.Thread(target=cleanup.run_cleanup, name="cleanup-api", daemon=True).start()
    return jsonify(ok=True, started="run_cleanup")


@app.post("/api/generate-nfos")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def api_generate_nfos():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    def _run():
        nfo_generator.generate_all()
        nfo_generator.fetch_local_images()
    threading.Thread(target=_run, name="nfo-api", daemon=True).start()
    return jsonify(ok=True, started="generate_nfos")


@app.get("/ui/api/maintenance")
@auth.require_role("admin")
def ui_api_maintenance():
    response = jsonify(maintenance.status(scheduler))
    response.headers["Cache-Control"] = "no-store"
    return response


def _run_maintenance(job_id, task, **kwargs):
    try:
        return jsonify(maintenance.run(job_id, task, **kwargs))
    except maintenance.MaintenanceFailed as exc:
        return jsonify(error=str(exc)), 500


@app.post("/ui/api/repair-strms")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_repair_strms():
    """Scan movie .strm files for expired direct TorBox CDN URLs and repair them.
    Files with a catbox token → left alone. Files with a direct URL:
      - if a virtual_item exists for that imdb_id → rewrite to catbox proxy URL
      - otherwise → delete the .strm and immediately requeue via processor
    """
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    return _run_maintenance("repair_strms", strm_generator.repair_expired_strms,
                            media_type="movie")


@app.post("/ui/api/torbox/scan-library")
@auth.require_auth
def ui_api_torbox_scan_library():
    """Scan TorBox's own library for torrents we have no record of (e.g. after
    a DB reset) and materialize .strm files for them, resolving titles via
    TMDB where possible."""
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    return _run_maintenance("scan_torbox", strm_generator.scan_torbox_library)


@app.post("/ui/api/spore/backfill")
@auth.require_role("admin")
def ui_api_spore_backfill():
    """Generate missing Spore stub .mkv + .minfo files for all existing virtual_items."""
    result = strm_generator.backfill_spore_stubs()
    return jsonify(**result)


@app.post("/ui/api/spore/regenerate")
@auth.require_role("admin")
def ui_api_spore_regenerate():
    """Force-regenerate stub MKVs with correct codec metadata.
    Pass ?token=<token> to regenerate a single item, or omit for all items."""
    token = request.args.get("token") or (request.json or {}).get("token")
    result = strm_generator.regenerate_spore_stubs(token=token)
    return jsonify(**result)


@app.post("/ui/api/migrate-canonical")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_migrate_canonical():
    """Rename all movie folders to TMDB canonical names and merge duplicates."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    return _run_maintenance("migrate_canonical", strm_generator.migrate_to_canonical_names)


@app.post("/ui/api/cleanup-duplicate-strms")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_cleanup_duplicate_strms():
    """Remove extra .strm files from folders that have more than one."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    return _run_maintenance("cleanup_duplicates", strm_generator.cleanup_duplicate_strms)


@app.post("/ui/api/series-backfill")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_series_backfill():
    """Import all Sonarr series + run series check to create .strm files for all episodes."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    threading.Thread(target=monitor.run_series_backfill, name="series-backfill", daemon=True).start()
    return jsonify(ok=True, started="series_backfill")


# ── New JSON APIs ─────────────────────────────────────────────────────────────

@app.get("/ui/api/health")
def ui_api_health():
    return jsonify(services=health.check_all())


@app.get("/ui/api/webhook-secret")
def ui_api_webhook_secret():
    """Return the effective webhook secret for display in the admin UI. Admin only."""
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    secret = _effective_webhook_secret()
    source = "env" if WEBHOOK_SECRET else "auto"
    return jsonify(secret=secret, source=source)


@app.get("/ui/api/stats")
@auth.require_role("admin")
def ui_api_stats():
    return jsonify(stats.get_overview())


@app.get("/ui/api/storage")
@auth.require_role("admin")
def ui_api_storage():
    return jsonify(folders=stats.get_storage_breakdown(30))


@app.get("/ui/api/activity")
@auth.require_role("admin")
def ui_api_activity():
    return jsonify(events=db.get_activity(50))


@app.get("/ui/api/torbox-list")
@auth.require_role("admin")
def ui_api_torbox_list():
    try:
        items = torbox.list_torrents()
        out = [{
            "id": t.get("id"),
            "name": t.get("name"),
            "hash": t.get("hash"),
            "size": t.get("size"),
            "download_state": t.get("download_state"),
            "download_finished": t.get("download_finished"),
            "progress": t.get("progress"),
            "created_at": t.get("created_at"),
            "file_count": len(t.get("files") or []),
        } for t in items]
        return jsonify(torrents=out)
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.post("/ui/torbox-delete")
@auth.require_role("admin")
def ui_torbox_delete():
    if not auth.is_admin():
        abort(403)
    torrent_id = request.form.get("torrent_id")
    if not torrent_id:
        return jsonify(error="missing torrent_id"), 400
    ok = torbox.delete_torrent(int(torrent_id))
    if ok:
        flash(f"Deleted torrent {torrent_id} from TorBox", "ok")
    else:
        flash(f"Failed to delete torrent {torrent_id}", "err")
    return redirect(url_for("ui_dashboard") + "#torbox")


@app.post("/ui/strm-rescan")
@auth.require_role("admin")
def ui_strm_rescan():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=strm_generator.run_and_refresh, name="strm-manual", daemon=True).start()
    flash("strm rescan started", "ok")
    return redirect(url_for("ui_dashboard"))


@app.post("/ui/test-notify")
@auth.require_role("admin")
def ui_test_notify():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    results = notify.test()
    return jsonify(results)


@app.post("/ui/api/search-candidates")
def ui_api_search_candidates():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    imdb_id = (request.form.get("imdb_id") or "").strip()
    media_type = request.form.get("media_type", "movie")
    season = int(request.form.get("season", 1))
    episode = int(request.form.get("episode", 1))
    if not re.fullmatch(r"tt\d{6,10}", imdb_id):
        return jsonify(error="invalid imdb id"), 400

    if media_type == "movie":
        streams = zilean.fetch_streams(imdb_id) if _settings_mod.get("ZILEAN_ENABLED", cfg.ZILEAN_ENABLED) else []
        candidates = torrentio.rank_streams(streams)
        if not candidates:
            streams = torrentio.fetch_streams("movie", imdb_id)
            candidates = torrentio.rank_streams(streams)
    else:
        streams = zilean.fetch_streams(imdb_id, season=season, episode=episode) if _settings_mod.get("ZILEAN_ENABLED", cfg.ZILEAN_ENABLED) else []
        candidates = torrentio.rank_streams(streams)
        if not candidates:
            streams = torrentio.fetch_streams("series", imdb_id, season=season, episode=episode)
            candidates = torrentio.rank_streams(streams)

    cached_hashes = torbox.check_cached([c.info_hash for c in candidates[:30]]) if candidates else set()
    out = [{
        "name": c.name,
        "info_hash": c.info_hash,
        "magnet": c.magnet,
        "quality": c.quality,
        "size": c.size,
        "seeders": c.seeders,
        "is_season_pack": getattr(c, "is_season_pack", False),
        "cached": c.info_hash in cached_hashes,
    } for c in candidates[:30]]
    return jsonify(candidates=out)


@app.post("/ui/add-magnet")
@auth.require_role("admin")
def ui_add_magnet():
    if not auth.is_admin():
        abort(403)
    magnet = (request.form.get("magnet") or "").strip()
    if not magnet.startswith("magnet:"):
        flash("Not a magnet link", "err")
        return redirect(url_for("ui_dashboard") + "#search")
    try:
        torbox.add_magnet(magnet, reason="manual")
        flash("Magnet added to TorBox  -  rescan will create .strm shortly", "ok")
        threading.Thread(target=strm_generator.run_and_refresh, name="strm-after-add", daemon=True).start()
    except Exception as exc:
        flash(f"Add failed: {exc}", "err")
    return redirect(url_for("ui_dashboard") + "#search")


@app.post("/ui/retry-request/<int:row_id>")
@auth.require_role("admin")
def ui_retry_request(row_id: int):
    if not auth.is_admin():
        abort(403)
    rows = [r for r in db.get_recent(1000) if r["id"] == row_id]
    if not rows:
        flash("Request not found", "err")
        return redirect(url_for("ui_dashboard"))
    r = rows[0]
    seasons = [int(s) for s in (r.get("seasons") or "").split(",") if s.strip().isdigit()]
    media_request = MediaRequest(
        title=r["title"], media_type=r["media_type"], imdb_id=r["imdb_id"], seasons=seasons,
    )
    threading.Thread(target=processor.process, args=(media_request,),
                     name=f"retry-{r['imdb_id']}", daemon=True).start()
    flash(f"Retrying {r['title']}", "ok")
    return redirect(url_for("ui_dashboard"))


@app.get("/ui/api/poster/<imdb_id>")
def ui_api_poster(imdb_id: str):
    media_type = request.args.get("type", "movie")
    path = tmdb.get_poster_path(imdb_id, media_type)
    return jsonify(poster=f"https://image.tmdb.org/t/p/w154{path}" if path else None)


@app.get("/ui/api/person/<int:person_id>")
def ui_api_person(person_id: int):
    """Actor/person detail: bio + combined filmography, for the clickable-cast view."""
    person = tmdb.person_details(person_id)
    if not person:
        return jsonify(error="not found"), 404
    return jsonify(**person)


@app.get("/ui/api/favorite-actors")
@auth.require_auth
def ui_api_favorite_actors_list():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    return jsonify(actors=db.get_favorite_actors(rec["id"]))


@app.post("/ui/api/favorite-actors/<int:person_id>")
@auth.require_auth
def ui_api_favorite_actors_add(person_id: int):
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True) or {}
    db.add_favorite_actor(rec["id"], person_id, p.get("name") or str(person_id), p.get("profile_path"))
    return jsonify(ok=True)


@app.post("/ui/api/favorite-actors/<int:person_id>/remove")
@auth.require_auth
def ui_api_favorite_actors_remove(person_id: int):
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    db.remove_favorite_actor(rec["id"], person_id)
    return jsonify(ok=True)


@app.get("/ui/api/genres")
def ui_api_genres():
    media_type = request.args.get("type", "movie")
    return jsonify(genres=tmdb.list_genres(media_type))


@app.get("/ui/api/auto-approve/genre-rules")
@auth.require_auth
def ui_api_auto_approve_genre_rules_get():
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    return jsonify(rules=auto_approve._genre_rules())


@app.post("/ui/api/auto-approve/genre-rules")
@auth.require_auth
def ui_api_auto_approve_genre_rules_set():
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    p = request.get_json(silent=True) or {}
    rules = p.get("rules")
    if not isinstance(rules, list):
        return jsonify(error="rules must be a list"), 400
    auto_approve.set_genre_rules(rules)
    return jsonify(ok=True)


@app.post("/ui/api/auto-approve/run-now")
@auth.require_auth
def ui_api_auto_approve_run_now():
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    import threading
    threading.Thread(target=auto_approve.run, name="auto-approve-manual", daemon=True).start()
    return jsonify(ok=True, started=True)


# ── Catbox lazy materialization ───────────────────────────────────────────────

def _parse_byte_range(range_hdr: str, file_size: int) -> tuple[int, int]:
    """Parse a single-range RFC 7233 'Range: bytes=...' header.

    Handles all three forms: 'start-end', 'start-' (to EOF), and the suffix
    form '-N' (last N bytes) - the suffix form was previously parsed as
    start=0,end=N (first N bytes) instead of the last N, since split("-", 1)
    on "-500" yields ("", "500") same as the "start-" case would if start
    were empty. Raises ValueError on anything unparsable."""
    _, ranges_str = range_hdr.split("=", 1)
    r_start_s, r_end_s = ranges_str.split("-", 1)
    if not r_start_s:
        if not r_end_s:
            raise ValueError(f"empty range: {range_hdr!r}")
        suffix_len = int(r_end_s)
        r_start = max(0, file_size - suffix_len)
        r_end = file_size - 1
    else:
        r_start = int(r_start_s)
        r_end = int(r_end_s) if r_end_s else file_size - 1
    if r_start < 0 or r_start >= file_size or r_start > r_end:
        # e.g. bytes=999999999- on a smaller file: without this, callers would
        # clamp r_end to file_size-1 and compute a negative Content-Length
        # instead of the correct 416 Range Not Satisfiable.
        raise ValueError(f"range {range_hdr!r} not satisfiable for file_size={file_size}")
    return r_start, r_end


@app.get("/stream/<token>")
def stream_redirect(token: str):
    """Catbox endpoint: 302 → /spore-stream/<token> (moov-first proxy).

    Redirecting to spore-stream instead of the raw CDN URL ensures all clients
    (Jellyfin, Plex direct-stream, Android TV) get moov-first MP4 so playback
    starts immediately. spore-stream handles catbox materialization itself.
    """
    ua  = request.headers.get("User-Agent", "?")[:80]
    rng = request.headers.get("Range", "-")
    log.info("stream: token=%s → /spore-stream/ ua=%r range=%s", token, ua, rng)
    return redirect(f"/spore-stream/{token}", code=302)


import cachetools as _cachetools
# Bounded to keep memory finite when a Plex transcoder churns through many
# distinct tokens; entries are cheap (int file_size) so 10k is generous.
# A cold size only spares FFmpeg's seek burst a HEAD per Range request, so it is
# short-lived and never decides whether a header build may run.
# Keys bind the captured full release identity, never only the stable token.
_spore_cold_sizes: "_cachetools.TTLCache[str, int]" = _cachetools.TTLCache(maxsize=10000, ttl=60)
_spore_probing: set  = set()  # tokens with a header build or probe in flight
_spore_probe_owners: dict = {}  # unique registration identity, protected by build lock


def _retire_spore_probe(token: str, owner: object) -> None:
    """A completed worker cannot retire a replacement's registration."""
    with _spore_build_lock:
        if _spore_probe_owners.get(token) is owner:
            del _spore_probe_owners[token]
            _spore_probing.discard(token)

# Tokens whose header build just failed: the next attempt waits this long, so a
# dead link is not rebuilt on every Range request.
_spore_build_failed: "_cachetools.TTLCache[str, bool]" = _cachetools.TTLCache(maxsize=10000, ttl=30)
_spore_build_lock = threading.Lock()


def _spore_source_key(token: str, identity: tuple | None = None) -> str:
    """Stable cache identity that changes when a virtual item changes release."""
    import spore_metadata
    if identity is None:
        item = db.get_virtual_item(token)
        if not isinstance(item, dict):
            raise ValueError('Spore source identity is unknown')
        identity = spore_metadata.release_identity(item)
    return spore_metadata.source_key(token, identity)

# One playback session reopens the source several times a minute (seek, transcode
# restart, client reconnect), so an unconditional liveness check would spend a CDN
# round trip re-confirming a link it confirmed moments ago.
_ALIVE_CHECK_TTL_SEC = 120
_spore_alive_cache: "_cachetools.TTLCache[str, bool]" = _cachetools.TTLCache(
    maxsize=10000, ttl=_ALIVE_CHECK_TTL_SEC
)

# Only these mean the link itself is no longer valid, which is the single case
# where re-resolving yields a working URL. Everything else, a 429 above all, keeps
# the cached URL: TorBox hands back the same URL, so re-resolving a live-but-
# throttled link doubles the request rate that is feeding the throttle. Same split
# as spore-nfs's errRateLimited.
_CDN_DEAD_STATUSES = frozenset({400, 401, 403, 404, 410})


def _cdn_url_alive(cdn_url: str) -> bool:
    """Confirm a cached CDN link still resolves, memoised for _ALIVE_CHECK_TTL_SEC.

    Only an explicit link-invalid status counts as dead. A 429, a transient 5xx or
    a HEAD that never answered are not evidence the link expired, so they keep the
    URL and stay uncached, leaving the next request to re-check.
    """
    if cdn_url in _spore_alive_cache:
        return True
    import requests as _req
    try:
        head = _req.head(cdn_url, timeout=5, allow_redirects=True)
    except Exception as exc:
        log.warning("spore-stream: liveness HEAD did not answer, assuming alive: %s", exc)
        return True
    if head.status_code in _CDN_DEAD_STATUSES:
        return False
    if head.status_code >= 400:
        log.info("spore-stream: CDN status=%d, url is live but busy", head.status_code)
        return True
    _spore_alive_cache[cdn_url] = True
    return True

# Per-CDN-fetch chunk size. TorBox's CDN rate-limits per *request*, so fetching
# in large gulps (vs many small ones) keeps a single transcode — which reads the
# file in bursts — under the per-file limit. 16 MiB cuts request count ~8x vs the
# old 2 MiB while staying well within mycelium's memory budget.
_SPORE_CHUNK = 16 << 20

# spore-nfs drops a request that has no answer after 30 s, and a player that
# opens a file sees nothing at all until then. So the first bytes wait for a
# busy CDN only this long from the start of the request (at least the shorter
# time when the link itself took long), then the caller gets 429 or 503 with
# Retry-After. Later bytes of a running stream keep waiting patiently.
_SPORE_FIRST_BYTES_SEC = 25.0
_SPORE_FIRST_BYTES_MIN_SEC = 5.0


_spore_tree_cache = {"snapshot": None}
_spore_tree_lock = threading.Lock()
_SPORE_TREE_TTL = 30.0  # seconds


def _build_spore_tree_json() -> str:
    from pathlib import Path
    import json as _json
    entries = []
    for item in db.get_all_virtual_items():
        strm_path_str = item.get("strm_path")
        if not strm_path_str:
            continue
        parts = Path(strm_path_str).parts
        # Take everything from the last "movies"/"series" segment onward,
        # regardless of what absolute prefix precedes it -- strm_path in the
        # DB isn't guaranteed to have been written with today's MEDIA_PATH
        # (older rows can predate an env change or come from a different
        # mount context), so relative_to() against the current MEDIA_PATH
        # silently drops anything that doesn't match exactly.
        rel_idx = None
        for i in range(len(parts) - 1, -1, -1):
            if parts[i] in ("movies", "series"):
                rel_idx = i
                break
        if rel_idx is None:
            continue
        rel = Path(*parts[rel_idx:])
        st = _spore_status_for(item["token"])
        cached, size = (st[0], st[1]) if st else (False, 0)
        entries.append({
            "token": item["token"],
            # Real container is unknown until first probe; .mkv is a safe
            # default since our proxy transparently redirects/remuxes
            # regardless of the client-visible extension.
            "path": str(rel.with_suffix(".mkv")),
            # cached => spore-nfs serves the real file (Direct Play); otherwise
            # it serves the on-disk stub. size is the real byte size when cached.
            "size": size,
            "cached": cached,
        })
    return _json.dumps({"entries": entries})


@app.get("/spore-nfs/tree")
def spore_nfs_tree():
    """Virtual directory tree for the spore-nfs server. spore-nfs polls this every
    ~10s and the response is a large (100k-entry, ~11MB) JSON. It is cached and
    rebuilt at most once per _SPORE_TREE_TTL under a lock: without the cache,
    concurrent polls each rebuilt it and piled up on the single gunicorn worker,
    starving playback (/spore-stream) under any added load."""
    # A non-empty library is not evidence that its cached-size map is ready.
    # Refuse the cold snapshot so NFS keeps its existing short startup retry
    # cadence instead of caching placeholder sizes for a full tree TTL.
    if not _spore_status_ready.is_set():
        return app.response_class(
            '{"error":"Cache status is initializing"}', status=503,
            mimetype="application/json",
            headers={"Retry-After": "10", "Cache-Control": "no-store"})
    import time as _t
    # Publish body and build-start proof together; separate fields permit an
    # old body to be paired with a newer generation during concurrent rebuilds.
    snapshot = _spore_tree_cache["snapshot"]
    if snapshot is None or (_t.monotonic() - snapshot[1]) >= _SPORE_TREE_TTL:
        with _spore_tree_lock:
            snapshot = _spore_tree_cache["snapshot"]
            if snapshot is None or (_t.monotonic() - snapshot[1]) >= _SPORE_TREE_TTL:
                built_ns = _t.monotonic_ns()
                body = _build_spore_tree_json()
                snapshot = (body, _t.monotonic(), built_ns)
                _spore_tree_cache["snapshot"] = snapshot
    return app.response_class(snapshot[0], mimetype="application/json", headers={
        "X-Spore-Tree-Built-Monotonic-Ns": str(snapshot[2])})


@app.get("/spore-nfs/size/<token>")
def spore_nfs_size(token: str):
    """Cheap file-size lookup for spore-nfs's Attr()/ReadDir(): a TorBox
    checkcached call, which reports cached files without adding anything to
    the account. Used for library scans; actual playback still goes through
    /spore-stream/<token>, which materializes for real."""
    # Fast path: answer from the background-refreshed status cache.
    st = _spore_status_for(token)
    if st is not None:
        return jsonify({"size": st[1], "cached": st[0]})
    # Cold fallback (token not swept yet): a live, non-materializing checkcached.
    item = db.get_virtual_item(token)
    if not item:
        abort(404)
    by_hash = torbox.check_cached_files([item["info_hash"]])
    entry = by_hash.get(item["info_hash"].lower())
    if not entry:
        # Not cached (or a torrent Mycelium has never checked yet): no size
        # to report without materializing, which a bulk scan must not do.
        return jsonify({"size": 0, "cached": False})
    size = strm_generator.spore_item_size(entry, item)
    return jsonify({"size": size, "cached": size > 0})


@app.get("/spore-stream/<token>")
def spore_stream_proxy(token: str):
    """Plex Spore proxy: serves moov-first MP4 with Range support.

    Cold cache: pass-through Range proxy to CDN while building .fsh in background.
    Warm cache: serve virtual moov-first layout so FFmpeg never seeks 15GB.
    """
    import time as _t
    import mp4_faststart

    started = _t.monotonic()
    ua  = request.headers.get("User-Agent", "?")[:80]
    rng = request.headers.get("Range", "-")

    # Native Plex analysis reaches media through the active Spore NFS library.
    # Serve the already-validated staged file for an analyzing queue item so
    # analyzer reads do not touch watch history or re-fetch the CDN object.
    local_media = enrichment.local_stream_path(token)
    if local_media is not None:
        log.info("spore-stream: local enrichment token=%s range=%s", token, rng)
        return send_file(
            str(local_media),
            mimetype="application/octet-stream",
            conditional=True,
        )

    url, release_snapshot = catbox.materialize_bound(token)
    if not url:
        log.warning("spore-stream: materialize FAILED token=%s ua=%r range=%s (%.1fs)",
                    token, ua, rng, _t.monotonic() - started)
        abort(404)

    # Materialized => this token is now in the TorBox account. Enqueue a flip so
    # spore-nfs serves the real file and Plex re-analyzes it ("watch once, becomes
    # NFS"). Bounded single-worker queue -- never spawns per-request threads, so a
    # burst (e.g. the preload) can't pile up and hang mycelium.
    _enqueue_flip(token)

    info = mp4_faststart.load_bound(token, release_snapshot)

    cdn_url = url

    import spore_metadata

    def _build_then_probe(cdn_url_: str, tok: str, owner: object,
                          built: "threading.Event | None" = None) -> None:
        try:
            with spore_metadata.guarded_release(tok, release_snapshot):
                _build_then_probe_locked(cdn_url_, tok, built)
        except ValueError:
            with _spore_build_lock:
                _spore_build_failed.pop(tok, None)
            log.info('spore-stream: release changed before/during build for token=%s', tok)
        finally:
            if built is not None:
                built.set()
            _retire_spore_probe(tok, owner)

    def _build_then_probe_locked(cdn_url_: str, tok: str,
                          built: "threading.Event | None" = None) -> None:
        import json as _json, subprocess as _sp
        import strm_generator as _sg, db as _db, mp4_faststart as _fs
        try:
            ok = False
            try:
                ok = mp4_faststart.build_and_cache(
                    cdn_url_, tok, source_key=_spore_source_key(tok))
            finally:
                if not ok:
                    with _spore_build_lock:
                        _spore_build_failed[tok] = True
                if built is not None:
                    built.set()
            if not ok:
                return

            # Skip if already probed and preferred_audio detection is done
            existing = _db.load_spore_tracks(tok)
            if existing and "preferred_audio_idx" in existing:
                return

            cp = _fs.extract_codec_private(tok)
            v_extra_hex = cp.hex() if cp else ""
            # The build may have replaced a retired link; probe the current one.
            cdn_url_ = catbox.materialize(tok, record_playback=False) or cdn_url_
            spore_metadata.assert_current(tok)

            res = _sp.run(
                ["ffprobe", "-v", "quiet", "-print_format", "json",
                 "-show_streams", "-show_format", cdn_url_],
                capture_output=True, timeout=60,
            )
            if res.returncode != 0:
                return
            data    = _json.loads(res.stdout)
            streams = data.get("streams", [])
            audio   = [s for s in streams if s.get("codec_type") == "audio"]
            subs    = [s for s in streams if s.get("codec_type") == "subtitle"]
            video   = [s for s in streams if s.get("codec_type") == "video"]
            v_codec = (video[0].get("codec_name") if video else None)
            dur     = float(data.get("format", {}).get("duration", 0) or 0)
            preferred_idx = _sg._preferred_audio_index(audio)
            spore_metadata.assert_current(tok)
            _db.save_spore_tracks(tok, {
                "audio": audio, "subs": subs, "duration_s": dur,
                "video_extradata_hex": v_extra_hex,
                "video_codec": v_codec,
                "preferred_audio_idx": preferred_idx,
            })
            if audio or subs or dur or v_extra_hex:
                _sg.update_stub_from_probe(tok, audio, subs, duration_s=dur or None,
                                           video_codec=v_codec,
                                           video_extradata_hex=v_extra_hex)
            if preferred_idx > 0:
                _sg.update_minfo_preferred_audio(tok, preferred_idx)
                log.info("spore-stream: preferred_audio=%d for token=%s (TrueHD -> fallback)",
                         preferred_idx, tok)
        except Exception as exc:
            log.warning("spore-stream: post-build probe failed for %s: %s", tok, exc)

    def _start_build() -> "threading.Event | None":
        """Start the header build and probe unless one is in flight or one
        failed moments ago. The event fires when the header attempt ends,
        before the slower ffprobe."""
        with _spore_build_lock:
            if token in _spore_probing or token in _spore_build_failed:
                return None
            owner = object()
            _spore_probe_owners[token] = owner
            _spore_probing.add(token)
        built = threading.Event()
        try:
            threading.Thread(target=_build_then_probe, args=(cdn_url, token, owner, built),
                             daemon=True, name=f"fsh-{token[:8]}").start()
        except BaseException:
            _retire_spore_probe(token, owner)
            raise
        return built

    if info is None:
        # First play of a cold catalog item (most of the backfilled library was
        # probed with build_fsh=False, so its .fsh is unbuilt). Wait briefly for
        # the header: if it finishes quickly this play uses the moov-first path
        # (fast start, no seek-to-EOF for the moov). A slow or failed build, or
        # one another request already started, falls through to the cold proxy.
        built = _start_build()
        if built is not None and built.wait(5.0):
            info = mp4_faststart.load_bound(token, release_snapshot)
            if info is not None:
                log.info("spore-stream: token=%s warmed synchronously (%.1fs)",
                         token, _t.monotonic() - started)

    try:
        spore_metadata.require_identity(token, release_snapshot)
        source_identity = _spore_source_key(token, release_snapshot)
    except ValueError:
        abort(502)  # A new request must resolve and bind the new release.

    first_bytes = {"give_up_at": max(started + _SPORE_FIRST_BYTES_SEC,
                                     _t.monotonic() + _SPORE_FIRST_BYTES_MIN_SEC)}

    def _raw_fetch(url_ref: str, start: int, end: int, file_size: int) -> bytes:
        # Read-only serving uses immutable release keys and checks around each
        # fetch; it must not wait for the background probe's long-held lock.
        spore_metadata.require_identity(token, release_snapshot)
        cache_key = f"{source_identity}:{file_size}"
        give_up_at = first_bytes["give_up_at"]
        def fetch_checked(s, e):
            data = mp4_faststart.fetch_range(url_ref, s, e, rate_waits_max=40, bounded_waits=False,
                                             give_up_at=give_up_at)
            spore_metadata.require_identity(token, release_snapshot)
            return data
        data = spore_readthrough.read_range(cache_key, start, end, file_size, fetch_checked,
                                            give_up_at=give_up_at)
        spore_metadata.require_identity(token, release_snapshot)
        return data

    def _refresh_bound_url():
        with spore_metadata.guarded_release(token, release_snapshot):
            fresh = catbox.materialize(token)
            spore_metadata.assert_current(token)
            return fresh

    def _busy_response(exc: Exception):
        status_code = int(getattr(exc, "status", 503) or 503)
        if status_code not in (429, 503):
            status_code = 503
        retry_after = max(1, int(getattr(exc, "retry_after", 5) or 5))
        log.warning(
            "spore-stream: upstream busy token=%s status=%d retry_after=%d: %s",
            token, status_code, retry_after, exc,
        )
        try:
            import metrics_prom
            metrics_prom.spore_http_backpressure_total.labels(
                status=str(status_code)).inc()
        except Exception:
            pass
        resp = Response("TorBox stream temporarily busy\n", status=status_code,
                        mimetype="text/plain")
        resp.headers["Retry-After"] = str(retry_after)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def _cold_proxy_response(file_size: int):
        """Range-passthrough straight to the CDN. Used both while the .fsh
        cache is still building and for the already-fast-start case below,
        where we still proxy (rather than 302) so Plex never caches the raw
        CDN URL."""
        if not file_size:
            abort(502)

        range_hdr = request.headers.get("Range")
        if range_hdr:
            try:
                r_start, r_end = _parse_byte_range(range_hdr, file_size)
            except Exception:
                abort(416)
            r_end  = min(r_end, file_size - 1)
            status = 206
        else:
            r_start, r_end, status = 0, file_size - 1, 200

        length = r_end - r_start + 1

        url_box = {"value": cdn_url}

        def _fetch_chunk(pos: int, end: int) -> bytes:
            try:
                return _raw_fetch(url_box["value"], pos, end, file_size)
            except Exception as exc:
                if getattr(exc, "status", None) in (429, 503):
                    raise
                catbox.invalidate_url_cache(token)
                fresh = _refresh_bound_url()
                if not fresh or fresh == url_box["value"]:
                    raise
                url_box["value"] = fresh
                return _raw_fetch(url_box["value"], pos, end, file_size)

        # Fetch before committing HTTP 200/206 headers. If TorBox is throttled,
        # Plex receives a real retryable response instead of a successful-looking
        # zero-byte body that causes a transcoder reopen loop.
        first_end = min(r_start + _SPORE_CHUNK - 1, r_end)
        try:
            first_data = _fetch_chunk(r_start, first_end)
        except Exception as exc:
            if getattr(exc, "status", None) in (429, 503):
                return _busy_response(exc)
            log.warning("spore-stream cold proxy: preflight failed token=%s: %s", token, exc)
            abort(502)

        first_bytes["give_up_at"] = None

        def _gen_passthrough():
            yield first_data
            pos = r_start + len(first_data)
            while pos <= r_end:
                end = min(pos + _SPORE_CHUNK - 1, r_end)
                try:
                    data = _fetch_chunk(pos, end)
                except Exception as exc:
                    log.warning("spore-stream cold proxy: stream failed pos=%d token=%s: %s",
                                pos, token, exc)
                    break
                if not data:
                    break
                yield data
                pos += len(data)

        resp = Response(
            stream_with_context(_gen_passthrough()),
            status=status,
            mimetype="video/mp4",
            direct_passthrough=True,
        )
        resp.headers["Accept-Ranges"]  = "bytes"
        resp.headers["Content-Length"] = str(length)
        if status == 206:
            resp.headers["Content-Range"] = f"bytes {r_start}-{r_end}/{file_size}"
        log.info("spore-stream: token=%s cold-proxy bytes=%d-%d/%d ua=%r",
                 token, r_start, r_end, file_size, ua)

        # Remove cold size once .fsh is ready so next request uses warm path
        if mp4_faststart.load_bound(token, release_snapshot) is not None:
            _spore_cold_sizes.pop(source_identity, None)

        return resp

    if info is None:
        # Cold cache: proxy Range requests to the CDN while the header builds,
        # so FFmpeg doesn't stall. Only a validated HEAD sets the size; a retired
        # link is re-resolved once, as _fetch_chunk does, rather than serving its
        # error body's length as the file.
        file_size = _spore_cold_sizes.get(source_identity, 0)
        if file_size < mp4_faststart.MIN_MEDIA_BYTES:
            try:
                file_size = mp4_faststart.probe_size(cdn_url)
            except Exception as exc:
                fresh = None
                if mp4_faststart.stale_link_status(getattr(exc, "status", None)):
                    with spore_metadata.guarded_release(token, release_snapshot):
                        fresh = mp4_faststart.refresh_url(token, cdn_url)
                        spore_metadata.assert_current(token)
                if not fresh:
                    log.warning("spore-stream: HEAD failed for cold token=%s: %s", token, exc)
                    abort(502)
                cdn_url = fresh
                try:
                    file_size = mp4_faststart.probe_size(cdn_url)
                except Exception as exc:
                    log.warning("spore-stream: HEAD failed for cold token=%s: %s", token, exc)
                    abort(502)
            _spore_cold_sizes[source_identity] = file_size

        return _cold_proxy_response(file_size)

    # CDN file is already moov-first (or a non-MP4 sentinel).
    # Non-MP4 files are proxied through the same shared read cache. A direct CDN
    # redirect would make each Watch Together viewer download duplicate bytes.
    # Already fast-start MP4 (ftyp_size > 0): proxy bytes through our server so
    #   Plex Server cannot cache the raw CDN URL. Plex stores our /spore-stream/
    #   URL instead; when any client (MiTV, Shield, etc.) plays, they always hit
    #   our server which resolves a fresh CDN URL — expired URLs never reach clients.
    if info.get("already_fast"):
        existing = db.load_spore_tracks(token)
        if (not existing or "preferred_audio_idx" not in existing) and _start_build():
            log.info("spore-stream: token=%s triggering background probe", token)
        if info["ftyp_size"] == 0:
            log.info("spore-stream: token=%s non-MP4 sentinel, shared proxy", token)
            _spore_cold_sizes[source_identity] = info["cdn_size"]
            return _cold_proxy_response(info["cdn_size"])
        # Already fast-start MP4: proxy bytes; Plex stores our URL not the CDN URL.
        log.info("spore-stream: token=%s already fast-start MP4, proxying bytes", token)
        _spore_cold_sizes[source_identity] = info["cdn_size"]
        return _cold_proxy_response(info["cdn_size"])

    file_size = info["cdn_size"]
    range_hdr = request.headers.get("Range")

    if range_hdr:
        try:
            v_start, v_end = _parse_byte_range(range_hdr, file_size)
        except Exception:
            abort(416)
        v_end  = min(v_end, file_size - 1)
        status = 206
    else:
        v_start, v_end, status = 0, file_size - 1, 200

    length = v_end - v_start + 1

    url_box = {"value": cdn_url}

    def _serve_chunk(pos: int, end: int) -> bytes:
        def raw_fetch(start: int, raw_end: int) -> bytes:
            return _raw_fetch(url_box["value"], start, raw_end, file_size)

        try:
            spore_metadata.require_identity(token, release_snapshot)
            data = mp4_faststart.serve_bytes(
                info, url_box["value"], pos, end, raw_fetch=raw_fetch)
            spore_metadata.require_identity(token, release_snapshot)
            return data
        except Exception as exc:
            if getattr(exc, "status", None) in (429, 503):
                raise
            catbox.invalidate_url_cache(token)
            fresh = _refresh_bound_url()
            if not fresh or fresh == url_box["value"]:
                raise
            url_box["value"] = fresh
            spore_metadata.require_identity(token, release_snapshot)
            data = mp4_faststart.serve_bytes(
                info, url_box["value"], pos, end, raw_fetch=raw_fetch)
            spore_metadata.require_identity(token, release_snapshot)
            return data

    first_end = min(v_start + _SPORE_CHUNK - 1, v_end)
    try:
        first_data = _serve_chunk(v_start, first_end)
    except Exception as exc:
        if getattr(exc, "status", None) in (429, 503):
            return _busy_response(exc)
        log.warning("spore-stream proxy: preflight failed token=%s: %s", token, exc)
        abort(502)

    first_bytes["give_up_at"] = None

    def _generate():
        yield first_data
        pos = v_start + len(first_data)
        while pos <= v_end:
            end = min(pos + _SPORE_CHUNK - 1, v_end)
            try:
                data = _serve_chunk(pos, end)
            except Exception as exc:
                log.warning("spore-stream proxy: stream failed v=%d token=%s: %s",
                            pos, token, exc)
                break
            if not data:
                break
            yield data
            pos += len(data)

    resp = Response(
        stream_with_context(_generate()),
        status=status,
        mimetype="video/mp4",
        direct_passthrough=True,
    )
    resp.headers["Accept-Ranges"]  = "bytes"
    resp.headers["Content-Length"] = str(length)
    if status == 206:
        resp.headers["Content-Range"] = f"bytes {v_start}-{v_end}/{file_size}"
    log.info("spore-stream: token=%s bytes=%d-%d/%d (%.1fs) ua=%r",
             token, v_start, v_end, file_size, _t.monotonic() - started, ua)
    return resp


@app.get("/ui/api/virtual-items")
@auth.require_role("admin")
def ui_api_virtual_items():
    items = db.get_all_virtual_items()
    return jsonify(items=[{
        "id": i["id"], "token": i["token"], "title": i["title"], "media_type": i["media_type"],
        "torbox_id": i["torbox_id"], "in_torbox": bool(i["torbox_id"]),
        "play_count": i["play_count"], "last_played": i["last_played"],
        "created_at": i["created_at"], "info_hash": i["info_hash"],
    } for i in items])


@app.post("/ui/api/virtual-items/<token>/re-resolve")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_re_resolve(token: str):
    """Clear fail state for a token and trigger a fresh materialize attempt."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    item = db.get_virtual_item(token)
    if not item:
        return jsonify(error="unknown token"), 404
    # Clear in-memory caches
    catbox.invalidate_url_cache(token)
    with catbox._fail_cache_lock:
        catbox._fail_cache.pop(token, None)
    # Reset persistent state
    import catbox as _catbox
    ckey = _catbox._content_key(item)
    if ckey:
        db.reset_playability_state(ckey)
    # Attempt fresh materialize in background, return immediately
    result: dict = {}
    import threading as _threading
    def _try():
        url = catbox.materialize(token, allow_readd=True)
        result["url"] = url
    t = _threading.Thread(target=_try, daemon=True)
    t.start()
    t.join(timeout=50)
    if result.get("url"):
        return jsonify(ok=True, resolved=True, title=item["title"])
    return jsonify(ok=True, resolved=False, title=item["title"],
                   hint="check logs  -  re-resolve attempted but no URL returned")


@app.get("/ui/api/playability-state")
@auth.require_role("admin")
def ui_api_playability_state():
    """Return degraded items with 3+ consecutive failures."""
    items = db.get_degraded_items(min_failures=3)
    return jsonify(items=items)


@app.get("/ui/api/integrity")
@auth.require_role("admin")
def ui_api_integrity():
    """Read-only data-integrity scan: surfaces empty/malformed imdb_id,
    missing hashes, duplicate content and orphan playability rows."""
    return jsonify(db.integrity_report())


@app.get("/ui/api/zilean/status")
@auth.require_role("admin")
def ui_api_zilean_status():
    """Status of the native Zilean index (mode, hash count, last sync/import)."""
    mode = _settings_mod.get("ZILEAN_MODE", cfg.ZILEAN_MODE)
    status = {"mode": mode}
    if mode == "native":
        import zilean_index
        status.update(zilean_index.get_status())
    return jsonify(status)


@app.post("/ui/api/zilean/sync")
def ui_api_zilean_sync():
    """Trigger an immediate native Zilean hashlist sync in the background."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    import threading as _threading
    import zilean_index
    force = bool(request.get_json(silent=True) and request.get_json(silent=True).get("force"))
    _threading.Thread(target=zilean_index.sync, kwargs={"force": force}, daemon=True).start()
    return jsonify(ok=True, started=True)


@app.post("/ui/api/zilean/import")
def ui_api_zilean_import():
    """One-time bulk import from an existing external Zilean's Postgres database
    into the native index. Connection settings come from the Zilean native
    settings group (Postgres host/port/db/user/password)."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    host = _settings_mod.get("ZILEAN_PG_HOST", cfg.ZILEAN_PG_HOST)
    if not host:
        return jsonify(error="ZILEAN_PG_HOST not configured"), 400
    import threading as _threading
    import zilean_index
    kwargs = dict(
        host=host,
        port=_settings_mod.get("ZILEAN_PG_PORT", cfg.ZILEAN_PG_PORT),
        dbname=_settings_mod.get("ZILEAN_PG_DB", cfg.ZILEAN_PG_DB),
        user=_settings_mod.get("ZILEAN_PG_USER", cfg.ZILEAN_PG_USER),
        password=_settings_mod.get("ZILEAN_PG_PASSWORD", cfg.ZILEAN_PG_PASSWORD),
    )
    _threading.Thread(target=zilean_index.import_from_postgres, kwargs=kwargs, daemon=True).start()
    return jsonify(ok=True, started=True)


@app.post("/ui/catbox-gc")
@auth.require_role("admin")
def ui_catbox_gc():
    if not auth.is_admin():
        abort(403)
    n = catbox.release_idle()
    flash(f"Released {n} idle torrent(s)", "ok")
    return redirect(url_for("ui_dashboard") + "#catbox")


@app.get("/ui/api/blacklist")
def ui_api_blacklist():
    return jsonify(items=db.get_all_failed_hashes())


@app.post("/ui/blacklist-clear/<info_hash>")
@auth.require_role("admin")
def ui_blacklist_clear(info_hash: str):
    if not auth.is_admin():
        abort(403)
    db.clear_failed_hash(info_hash)
    flash(f"Cleared blacklist for {info_hash[:12]}…", "ok")
    return redirect(url_for("ui_dashboard") + "#blacklist")


@app.post("/ui/backup-now")
@auth.require_role("admin")
def ui_backup_now():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=backup.run, name="backup-manual", daemon=True).start()
    flash("DB backup started", "ok")
    return redirect(url_for("ui_dashboard"))


@app.get("/ui/api/backups")
def ui_api_backups():
    if not auth.is_admin():
        abort(403)
    return jsonify(backups=backup.list_backups())


@app.post("/ui/backup-restore")
@auth.require_role("admin")
def ui_backup_restore():
    if not auth.is_admin():
        abort(403)
    name = request.form.get("name", "").strip()
    if not backup.restore(name):
        flash(f"Restore failed for {name}", "err")
        return redirect(url_for("ui_dashboard") + "#catbox")
    flash(f"Restored {name}. Restart the container to load the new DB.", "ok")
    return redirect(url_for("ui_dashboard") + "#catbox")


# ── Upgrader / consolidation / trending triggers ──────────────────────────────

@app.post("/ui/auto-upgrade")
@auth.require_role("admin")
def ui_auto_upgrade():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=upgrader.run_auto_upgrade, name="upgrade-manual", daemon=True).start()
    flash("Auto-upgrade scan started", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/pack-consolidate")
@auth.require_role("admin")
def ui_pack_consolidate():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=upgrader.run_pack_consolidation, name="pack-manual", daemon=True).start()
    flash("Season-pack consolidation started", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/trending-now")
@auth.require_role("admin")
def ui_trending_now():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=trending.run, name="trending-manual", daemon=True).start()
    flash("Trending pre-cache started", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/continue-watching")
@auth.require_role("admin")
def ui_continue_watching():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=continue_watching.prioritize_next_episodes,
                     name="cw-manual", daemon=True).start()
    flash("Continue-watching scan started", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.get("/ui/api/settings")
def ui_api_settings():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    import settings
    return jsonify(groups=settings.all_for_ui(), hot_reload=list(settings.HOT_RELOAD))


_NOTIFICATION_KEYS = {"NOTIFY_ON_SUCCESS", "NOTIFY_ON_FAILURE",
                      "DISCORD_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}


@app.post("/ui/api/settings/notifications")
@auth.require_auth
def ui_api_settings_notifications_set():
    """Focused write endpoint for the React Settings page's Notifications card."""
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    import settings as _s
    p = request.get_json(silent=True) or {}
    for key, value in p.items():
        if key not in _NOTIFICATION_KEYS:
            continue
        if key in _s._BOOL_KEYS:
            _s.set(key, bool(value))
        else:
            _s.set(key, value)
    return jsonify(ok=True)


@app.post("/ui/settings")
@auth.require_role("admin")
def ui_save_settings():
    if not auth.is_admin():
        abort(403)
    import settings
    saved = 0
    for raw_key, raw_value in request.form.items():
        if not raw_key.startswith("setting_"):
            continue
        key = raw_key[8:]
        # Checkbox semantics: only the box's value if checked; we emit hidden "false"
        # before each checkbox so the value always arrives. Handle multi-value here.
        values = request.form.getlist(raw_key)
        value = values[-1] if values else raw_value
        try:
            if key in settings._BOOL_KEYS:
                settings.set(key, str(value).lower() in ("1", "true", "yes", "on"))
            elif value == "":
                settings.set(key, None)
            else:
                settings.set(key, value)
            saved += 1
        except ValueError as exc:
            flash(str(exc), "error")
    flash(f"Saved {saved} setting(s). Hot-reload settings apply immediately; others need a restart.", "ok")
    return redirect(url_for("ui_dashboard") + "#settings")


@app.post("/ui/settings-reset/<key>")
@auth.require_role("admin")
def ui_settings_reset(key: str):
    if not auth.is_admin():
        abort(403)
    import settings
    settings.set(key, None)
    flash(f"Reset {key} to .env default", "ok")
    return redirect(url_for("ui_dashboard") + "#settings")


# ── Robustness endpoints ──────────────────────────────────────────────────────

@app.get("/ui/api/orphans")
@auth.require_role("admin")
def ui_api_orphans():
    return jsonify(library_sync.orphans())


def _library_import_and_resolve():
    library_sync.import_existing()
    library_sync.resolve_unknowns()
    library_sync.import_series_to_monitored()
    nfo_generator.generate_all()
    nfo_generator.fetch_local_images()


@app.post("/ui/library-import")
@auth.require_role("admin")
def ui_library_import():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=_library_import_and_resolve,
                     name="lib-import", daemon=True).start()
    flash("Library import started  -  check Logs for progress", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/recovery")
@auth.require_role("admin")
def ui_recovery():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=recovery.run, name="recovery-wizard", daemon=True).start()
    flash("Recovery wizard started  -  runs integrity check + cleanup + import + strm scan", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/db-vacuum")
@auth.require_role("admin")
def ui_db_vacuum():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=db.vacuum, name="db-vacuum", daemon=True).start()
    flash("DB vacuum started", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/db-prune")
@auth.require_role("admin")
def ui_db_prune():
    if not auth.is_admin():
        abort(403)
    threading.Thread(target=lambda: db.prune_old(90), name="db-prune", daemon=True).start()
    flash("Pruning rows older than 90 days", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


@app.post("/ui/quota-check")
@auth.require_role("admin")
def ui_quota_check():
    if not auth.is_admin():
        abort(403)
    threading.Thread(
        target=lambda: torbox.check_quota_and_warn(QUOTA_WARN_TORRENT_COUNT, QUOTA_WARN_SIZE_GB),
        name="quota-manual", daemon=True,
    ).start()
    flash("Quota check started", "ok")
    return redirect(url_for("ui_dashboard") + "#overview")


_seerr_bp = seerr_compat.create_blueprint(
    db, tmdb,
    lambda title, imdb_id, mt, tmdb_id: _kick_off_processing(title, imdb_id, mt, tmdb_id),
    APP_VERSION)
_csrf.exempt(_seerr_bp)
app.register_blueprint(_seerr_bp)

# Signed integration API: bearer assertions only, no cookies or CSRF tokens. Disabled
# (answers 404) unless INTEGRATION_ENABLED is set.
import integration_api
_csrf.exempt(integration_api.bp)
app.register_blueprint(integration_api.bp)
# Receiver requests run through the same executor as requests made in the web UI.
integration_api.REQUEST_DISPATCHER = lambda *args: _kick_off_processing(*args)


# ── Retry queue + show overrides + metrics + TorBox usage ─────────────────────

@app.get("/ui/api/retry-queue")
@auth.require_role("admin")
def ui_api_retry_queue():
    return jsonify(items=db.get_pending_retries())


@app.get("/ui/api/requests/all")
@auth.require_role("admin")
def ui_api_all_requests():
    rows = db.get_recent(5000)
    return jsonify(items=rows)


@app.get("/ui/api/requests/status")
def ui_api_request_status():
    imdb_id = request.args.get("imdb_id")
    if not imdb_id:
        return jsonify(error="imdb_id required"), 400
    row = db.get_request_by_imdb(imdb_id)
    if not row:
        return jsonify(status="not_found")
    library_status.enrich([row])
    return jsonify(status=row.get("library_status"), imdb_id=imdb_id)


@app.get("/ui/api/requests/failed")
@auth.require_role("admin")
def ui_api_failed_requests():
    rows = [r for r in db.get_recent(500) if r.get("status") == "failed"]
    library_status.enrich(rows)
    return jsonify(items=[r for r in rows if r.get("library_status") == "failed"])


@app.post("/ui/api/requests/<int:row_id>/retry")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_retry_request(row_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    rows = [r for r in db.get_recent(1000) if r["id"] == row_id]
    if not rows:
        return jsonify(error="not found"), 404
    r = rows[0]
    seasons = [int(s) for s in (r.get("seasons") or "").split(",") if s.strip().isdigit()]
    media_request = MediaRequest(
        title=r["title"], media_type=r["media_type"], imdb_id=r["imdb_id"], seasons=seasons,
    )
    db.update_request(row_id, "pending")
    threading.Thread(target=processor.process, args=(media_request,),
                     name=f"retry-{r['imdb_id']}", daemon=True).start()
    return jsonify(ok=True, title=r["title"])


@app.post("/ui/api/requests/<int:row_id>/delete")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_delete_request(row_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    with db._connect() as conn:
        cur = conn.execute("DELETE FROM requests WHERE id=?", (row_id,))
        conn.commit()
        if cur.rowcount == 0:
            return jsonify(error="not found"), 404
    return jsonify(ok=True)


@app.get("/ui/api/torbox-usage")
@auth.require_role("admin")
def ui_api_torbox_usage():
    summary = torbox.get_usage_summary()
    user = torbox.get_user_info() or {}
    return jsonify(usage=summary, plan=user.get("plan") if isinstance(user, dict) else None)


@app.get("/ui/api/metrics-summary")
@auth.require_role("admin")
def ui_api_metrics_summary():
    return jsonify(
        quality=db.get_metric_summary("quality_added", days=30),
        sources=db.get_metric_summary("source_win", days=30),
        latency=db.get_metric_summary("latency_seconds", days=30),
        failures=db.get_metric_summary("request_failed", days=30),
    )


@app.get("/ui/api/show-overrides")
def ui_api_show_overrides():
    return jsonify(items=db.get_all_show_overrides())


@app.post("/ui/show-override")
@auth.require_role("admin")
def ui_show_override():
    if not auth.is_admin():
        abort(403)
    imdb_id = (request.form.get("imdb_id") or "").strip()
    if not re.fullmatch(r"tt\d{6,10}", imdb_id):
        flash("Invalid IMDB ID", "err")
        return redirect(url_for("ui_dashboard") + "#overrides")
    quality = request.form.get("quality_preference") or None
    allow_4k_raw = request.form.get("allow_4k")
    prefer_hevc_raw = request.form.get("prefer_hevc")
    allow_4k = None if not allow_4k_raw else allow_4k_raw == "true"
    prefer_hevc = None if not prefer_hevc_raw else prefer_hevc_raw == "true"
    notes = request.form.get("notes") or None
    db.upsert_show_override(imdb_id, quality, allow_4k, prefer_hevc, notes)
    flash(f"Saved override for {imdb_id}", "ok")
    return redirect(url_for("ui_dashboard") + "#overrides")


@app.post("/ui/show-override-delete/<imdb_id>")
@auth.require_role("admin")
def ui_show_override_delete(imdb_id: str):
    if not auth.is_admin():
        abort(403)
    db.delete_show_override(imdb_id)
    flash(f"Cleared override for {imdb_id}", "ok")
    return redirect(url_for("ui_dashboard") + "#overrides")


# ── WebDAV (opt-in, mount via davfs2 from DSM host) ───────────────────────────

import webdav

_WEBDAV_METHODS = ["OPTIONS", "GET", "HEAD", "PROPFIND"]


# ── Discover (TMDB) ──────────────────────────────────────────────────────────

@app.get("/ui/api/discover/search")
def ui_api_discover_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(results=[])
    page = int(request.args.get("page") or "1")
    results = tmdb.multi_search(q, page=page)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


def _enrich_library_status(items: list[dict]) -> None:
    """Use the same indexed-library status as details and request history."""
    library_status.enrich(items)
    # Watched-only titles may have no library identity yet.
    missing = [it for it in items if it.get("tmdb_id") and not it.get("imdb_id")]
    rec = auth.current_user_record()
    if missing and rec and rec.get("id"):
        ids = [it["tmdb_id"] for it in missing]
        with db._connect() as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='trakt_watched'").fetchone():
                return
            rows = conn.execute(
                f"SELECT tmdb_id, media_type, imdb_id FROM trakt_watched "
                f"WHERE user_id=? AND tmdb_id IN ({','.join('?' for _ in ids)})",
                [rec["id"]] + ids,
            ).fetchall()
        watched = {(library_status.media_kind(r["media_type"]), r["tmdb_id"]): r["imdb_id"] for r in rows}
        for item in missing:
            item["imdb_id"] = watched.get((library_status.media_kind(item.get("media_type")), item["tmdb_id"]))


def _filter_by_language(items: list[dict]) -> list[dict]:
    """Apply the logged-in user's Discover language include/exclude preference
    to a list of normalized TMDB items (in place semantics via return value).
    Include wins when both are set for the same language. Items with no
    original_language (rare) are never filtered out."""
    rec = auth.current_user_record()
    if not rec:
        return items
    include = {l.strip().lower() for l in (rec.get("discover_language_include") or "").split(",") if l.strip()}
    exclude = {l.strip().lower() for l in (rec.get("discover_language_exclude") or "").split(",") if l.strip()}
    if not include and not exclude:
        return items
    out = []
    for it in items:
        lang = (it.get("original_language") or "").lower()
        if not lang:
            out.append(it)
            continue
        if include:
            if lang in include:
                out.append(it)
            continue
        if lang not in exclude:
            out.append(it)
    return out


def _user_region() -> str:
    """Region from ?region= param, or from the logged-in user's profile, or system default."""
    r = request.args.get("region")
    if r:
        return r
    rec = auth.current_user_record()
    if rec and rec.get("region"):
        return rec["region"]
    return cfg.AUTO_ADD_REGION


@app.get("/ui/api/discover/trending")
def ui_api_discover_trending():
    media = request.args.get("type", "all")  # all | movie | tv
    window = request.args.get("window", "week")  # day | week
    results = tmdb.trending(media, window)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/popular")
def ui_api_discover_popular():
    media = request.args.get("type", "movie")
    region = _user_region()
    results = tmdb.popular(media, region=region)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/top-rated")
def ui_api_discover_top_rated():
    media = request.args.get("type", "movie")
    results = tmdb.top_rated(media)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/now-playing")
def ui_api_discover_now_playing():
    region = _user_region()
    results = tmdb.now_playing(region=region)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/upcoming")
def ui_api_discover_upcoming():
    region = _user_region()
    results = tmdb.upcoming(region=region)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/on-the-air")
def ui_api_discover_on_the_air():
    results = tmdb.on_the_air()
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/providers")
def ui_api_discover_providers():
    media = request.args.get("type", "movie")
    region = _user_region()
    return jsonify(providers=tmdb.list_providers(media, region=region))


@app.get("/ui/api/discover/by-provider")
def ui_api_discover_by_provider():
    media = request.args.get("type", "movie")
    pid = int(request.args.get("provider_id") or "0")
    region = _user_region()
    sort = request.args.get("sort_by", "popularity.desc")
    if not pid:
        return jsonify(error="provider_id required"), 400
    results = tmdb.discover_by_provider(media, pid, region=region, sort_by=sort)
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/by-genre")
def ui_api_discover_by_genre():
    media = request.args.get("type", "movie")
    genre_id = int(request.args.get("genre_id") or "0")
    if not genre_id:
        return jsonify(error="genre_id required"), 400
    year_from = request.args.get("year_from")
    year_to = request.args.get("year_to")
    results = tmdb.discover_by_genre(
        media, genre_id,
        year_from=int(year_from) if year_from else None,
        year_to=int(year_to) if year_to else None,
    )
    results = _filter_by_language(results)
    _enrich_library_status(results)
    return jsonify(results=results)


@app.get("/ui/api/discover/genre-tabs")
def ui_api_discover_genre_tabs():
    """Public: enabled genre-tab configs for the Discover page rows."""
    import json
    import settings as _s
    raw = _s.get("DISCOVER_GENRE_TABS", "[]")
    try:
        tabs = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (TypeError, ValueError):
        tabs = []
    return jsonify(tabs=[t for t in tabs if t.get("enabled")])


@app.get("/ui/api/discover/genre-tabs/config")
@auth.require_auth
def ui_api_discover_genre_tabs_config_get():
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    import json
    import settings as _s
    raw = _s.get("DISCOVER_GENRE_TABS", "[]")
    try:
        tabs = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (TypeError, ValueError):
        tabs = []
    return jsonify(tabs=tabs)


@app.post("/ui/api/discover/genre-tabs/config")
@auth.require_auth
def ui_api_discover_genre_tabs_config_set():
    if not auth.is_admin():
        return jsonify(error="unauthorized"), 401
    import json
    import settings as _s
    p = request.get_json(silent=True) or {}
    tabs = p.get("tabs")
    if not isinstance(tabs, list):
        return jsonify(error="tabs must be a list"), 400
    _s.set("DISCOVER_GENRE_TABS", json.dumps(tabs))
    return jsonify(ok=True)


@app.get("/ui/api/discover/details")
def ui_api_discover_details():
    media = request.args.get("type", "movie")
    tmdb_id = int(request.args.get("id") or "0")
    region = _user_region()
    if not tmdb_id:
        return jsonify(error="id required"), 400
    detail = tmdb.details(media, tmdb_id, region=region)
    if not detail:
        return jsonify(error="not found"), 404
    detail = dict(detail, media_type=media, tmdb_id=tmdb_id)
    library_status.enrich([detail])
    return jsonify(detail)


@app.post("/ui/api/discover/add")
def ui_api_discover_add():
    """One-click add: resolve TMDB→IMDB, queue for processing.
    For TV the payload may include monitor_mode ('all'|'future'|'selected')
    and seasons (list of season numbers, used when mode is 'selected')."""
    payload = request.get_json(silent=True)
    try:
        request_scope = native_scopes.prepare(payload)
    except native_scopes.ScopeError as exc:
        return jsonify(error=str(exc)), 400
    raw_body_sha256 = hashlib.sha256(request.get_data()).hexdigest()
    tmdb_id = payload.get("tmdb_id")
    media_type = payload.get("media_type") or "movie"
    title = payload.get("title") or ""
    monitor_mode = payload.get("monitor_mode") or "all"
    seasons = payload.get("seasons") or None
    if not tmdb_id or not title:
        return jsonify(error="tmdb_id and title required"), 400
    if media_type not in ("movie", "tv"):
        return jsonify(error="invalid media type"), 400

    imdb_id = tmdb.tmdb_to_imdb(tmdb_id, media_type=media_type)
    if not seerr_compat.IMDB_RE.match(imdb_id or ""):
        return jsonify(error="could not resolve imdb_id"), 400

    user_rec = auth.current_user_record()
    if user_rec and user_rec.get("id"):
        # Multi-user mode: go through approval flow
        auto = bool(user_rec.get("auto_approve")) or user_rec.get("role") == "admin"
        status = "approved" if auto else "pending"
        rid = db.create_user_request(user_rec["id"], imdb_id, tmdb_id, media_type,
                                       title, status=status,
                                       seasons=request_scope.get('seasons'), request_scope=request_scope,
                                       raw_body_sha256=raw_body_sha256)
        if status == "approved":
            import native_request_dispatch as dispatch
            outcome = dispatch.run(rid, _kick_off_processing)
        else:
            outcome = None
        return jsonify(status=status, request_id=rid, imdb_id=imdb_id, request_scope=request_scope, request_dispatch=outcome)

    # Single-user / legacy mode: process immediately
    _kick_off_processing(title, imdb_id, media_type, tmdb_id, monitor_mode, seasons)
    return jsonify(status="queued", imdb_id=imdb_id)


def _kick_off_processing(title: str, imdb_id: str, media_type: str,
                          tmdb_id: int | None = None,
                          monitor_mode: str = "all",
                          seasons: list[int] | None = None,
                          future_starts_on: str | None = None) -> None:
    from webhook_parser import MediaRequest
    if not seerr_compat.IMDB_RE.match(imdb_id or ""):
        log.warning("not processing %r: no usable IMDb id", title)
        return
    if media_type == "tv":
        try:
            if monitor_mode == "selected" and seasons:
                monitored = list(seasons)
            else:
                show = tmdb.get_show_info(tmdb_id) if tmdb_id else None
                n_seasons = (show or {}).get("number_of_seasons") or 1
                monitored = list(range(1, n_seasons + 1))
            if future_starts_on is not None:
                native_scopes.validate({'kind':'future','starts_on':future_starts_on}, 'tv')
            # One transaction reads the shared row, merges this request into it and writes it.
            db.upsert_monitored_series(imdb_id, tmdb_id, title, monitored, monitor_mode=monitor_mode,
                                       added_at_date=future_starts_on, merge=monitor.shared_request)
        except Exception as exc:
            log.warning("upsert_monitored_series failed: %s", exc)
            # A scoped owned dispatch must never fabricate a season after metadata/storage failure.
            if future_starts_on is not None or monitor_mode == 'selected':
                raise
            monitored = seasons or [1]
        # 'future' mode: don't eagerly fetch the back-catalog  -  let the monitor
        # pick up episodes as they air. Eagerly process only for all/selected.
        process_seasons = [] if monitor_mode == "future" else monitored
        req = MediaRequest(title=title, media_type="series",
                            imdb_id=imdb_id, seasons=process_seasons, tmdb_id=tmdb_id)
        if not process_seasons:
            # Nothing to fetch now; the series is monitored and the periodic
            # check will grab future episodes.
            return
    else:
        req = MediaRequest(title=title, media_type="movie", imdb_id=imdb_id, seasons=[], tmdb_id=tmdb_id)
    threading.Thread(
        target=processor.process, args=(req,),
        name=f"discover-{imdb_id}", daemon=True,
    ).start()


# ── Watchlist (per user) ─────────────────────────────────────────────────────

@app.get("/ui/api/watchlist")
def ui_api_watchlist_get():
    rec = auth.current_user_record()
    if not rec or not rec.get("id"):
        return jsonify(items=[])
    items = db.get_watchlist(rec["id"])
    imdb_ids = [w["imdb_id"] for w in items if w.get("imdb_id")]
    if imdb_ids:
        with db._connect() as conn:
            ph = ",".join("?" * len(imdb_ids))
            # Enrich poster_path from poster_cache for items missing it
            poster_rows = conn.execute(
                f"SELECT imdb_id, poster_path FROM poster_cache WHERE imdb_id IN ({ph})",
                imdb_ids,
            ).fetchall()
            poster_map = {r["imdb_id"]: r["poster_path"] for r in poster_rows}
        for w in items:
            if not w.get("poster_path") and w.get("imdb_id"):
                w["poster_path"] = poster_map.get(w["imdb_id"])
    library_status.enrich(items)
    return jsonify(items=items)


@app.post("/ui/api/watchlist/add")
def ui_api_watchlist_add():
    rec = auth.current_user_record()
    if not rec or not rec.get("id"):
        return jsonify(error="login required"), 401
    p = request.get_json(silent=True) or {}
    imdb = (p.get("imdb_id") or "").strip()
    if not imdb:
        return jsonify(error="imdb_id required"), 400
    db.add_to_watchlist(rec["id"], imdb, p.get("tmdb_id"),
                         p.get("media_type") or "movie",
                         p.get("title") or "", p.get("poster_path"))
    return jsonify(ok=True)


@app.post("/ui/api/watchlist/remove")
def ui_api_watchlist_remove():
    rec = auth.current_user_record()
    if not rec or not rec.get("id"):
        return jsonify(error="login required"), 401
    p = request.get_json(silent=True) or {}
    db.remove_from_watchlist(rec["id"], (p.get("imdb_id") or "").strip(),
                              p.get("media_type") or "movie")
    return jsonify(ok=True)


# ── User requests (approval flow) ────────────────────────────────────────────

@app.get("/ui/api/user-requests")
def ui_api_user_requests():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(items=[])
    status = request.args.get("status") or None
    mine_only = request.args.get("mine") == "1"
    if mine_only or rec.get("role") != "admin":
        items = db.get_user_requests(user_id=rec["id"], status=status)
    else:
        items = db.get_user_requests(status=status)
    library_status.enrich(items)
    return jsonify(items=items)


@app.post("/ui/api/user-requests/<int:req_id>/approve")
@auth.require_role("admin")
def ui_api_user_request_approve(req_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    rec = auth.current_user_record()
    r = db.get_user_request(req_id)
    if not r:
        return jsonify(error="not found"), 404
    if r["status"] != "pending":
        return jsonify(error="request already reviewed"), 409
    if not seerr_compat.IMDB_RE.match(r.get("imdb_id") or ""):
        return jsonify(error="metadata identity unresolved"), 400
    try:
        r, scope = db.review_native_request(req_id, 'approved', rec['id'])
    except KeyError:
        return jsonify(error='not found'), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    import native_request_dispatch as dispatch
    outcome = dispatch.run(req_id, _kick_off_processing)
    return jsonify(ok=True, status='approved', request_id=req_id, request_scope=scope, request_dispatch=outcome)



@app.post("/ui/api/user-requests/<int:req_id>/retry-dispatch")
@auth.require_role("admin")
def ui_api_user_request_retry_dispatch(req_id: int):
    """Explicit bounded retry only after a proven pre-handoff failure."""
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    import native_request_dispatch as dispatch
    payload = request.get_json(silent=True)
    if type(payload) is not dict or set(payload) != {'attempt'} or type(payload['attempt']) is not int:
        return jsonify(error='exact dispatch attempt required'), 400
    try:
        outcome = dispatch.run(req_id, _kick_off_processing, expected_attempt=payload['attempt'])
    except dispatch.DispatchConflict as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True, status='approved', request_id=req_id, request_dispatch=outcome)


@app.post("/ui/api/user-requests/<int:req_id>/deny")
@auth.require_role("admin")
def ui_api_user_request_deny(req_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    rec = auth.current_user_record()
    p = request.get_json(silent=True) or {}
    try:
        db.review_native_request(req_id, 'denied', rec['id'], p.get('note'))
    except KeyError:
        return jsonify(error='not found'), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    return jsonify(ok=True)



# ── User management (admin) ──────────────────────────────────────────────────

@app.get("/ui/api/wanted-movies")
def ui_api_wanted_movies():
    return jsonify(items=db.get_wanted_movies())


@app.post("/ui/api/wanted-recheck")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_wanted_recheck():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    def _run():
        try:
            upgrader.recheck_wanted()
            monitor.run_series_check()
        except Exception as exc:
            logging.getLogger(__name__).error("wanted-recheck-manual failed: %s", exc)
    threading.Thread(target=_run, name="wanted-recheck-manual", daemon=True).start()
    return jsonify(ok=True, message="wanted recheck started")


@app.post("/ui/search-all-wanted")
@auth.require_role("admin")
def ui_search_all_wanted():
    if not auth.is_admin():
        abort(403)
    def _run():
        upgrader.recheck_wanted()
        monitor.run_series_check()
    threading.Thread(target=_run, name="wanted-search-all", daemon=True).start()
    flash("Search all wanted started  -  this may take a while.", "info")
    return redirect(url_for("ui_dashboard") + "#wanted")


@app.get("/ui/api/wanted-episodes")
def ui_api_wanted_episodes():
    db.reconcile_wanted_episodes()
    return jsonify(items=db.get_wanted_episodes_with_search())


@app.post("/ui/api/wanted-episodes/<int:episode_id>/search")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_wanted_episode_search(episode_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    episode = next(
        (row for row in db.get_all_wanted_episodes() if row["id"] == episode_id),
        None,
    )
    if not episode:
        return jsonify(error="unknown wanted episode"), 404

    def _run():
        try:
            monitor._retry_episode(episode)
        except Exception as exc:
            log.error("manual episode search failed for id=%s: %s", episode_id, exc)

    threading.Thread(
        target=_run, name=f"wanted-episode-{episode_id}", daemon=True).start()
    return jsonify(ok=True, message="episode search started")


@app.get("/ui/api/search-trace/<path:content_key>")
@auth.require_role("admin")
def ui_api_search_trace(content_key: str):
    return jsonify(db.get_search_trace(content_key))


@app.get("/ui/api/identity-repair")
@auth.require_role("admin")
def ui_api_identity_repair_status():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    return jsonify(gaps=db.get_identity_gap_counts(),
                   history=db.get_identity_repair_summary())


@app.post("/ui/api/identity-repair")
@_csrf.exempt
@_browser_csrf
@auth.require_role("admin")
def ui_api_identity_repair_run():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403

    def _run():
        identity_repair.run(batch=cfg.IDENTITY_REPAIR_BATCH)

    threading.Thread(target=_run, name="identity-repair-manual", daemon=True).start()
    return jsonify(ok=True, message="identity repair started")


@app.get("/ui/api/library/status-map")
def ui_api_library_status_map():
    """Legacy poster-status map, using the same library presence as details."""
    rows = library_status.by_tmdb()
    result = {f"{kind}:{tid}": row["status"] for (kind, tid), row in rows.items()}
    # Numeric-only keys are safe only when movie and TV identities do not collide.
    for (kind, tid), row in rows.items():
        other = "tv" if kind == "movie" else "movie"
        if (other, tid) not in rows:
            result[str(tid)] = row["status"]
    return jsonify(result)


@app.get("/ui/api/library/movies")
def ui_api_library_movies():
    """Return movie library presence without rewriting processing history."""
    rows = db.get_recent(10000)
    library_status.enrich(rows)
    seen = set()
    items = []
    for r in rows:
        if r.get("media_type") != "movie":
            continue
        imdb = r.get("imdb_id", "")
        if imdb in seen:
            continue
        seen.add(imdb)
        items.append({
            "title": r.get("title") or "Unknown",
            "imdb_id": imdb,
            "tmdb_id": r.get("tmdb_id"),
            "quality": r.get("quality"),
            "status": r.get("library_status"),
            "processing_status": r.get("status"),
            "source": r.get("source"),
            "created_at": r.get("created_at"),
            "year": r.get("year"),
        })
    # Enrich with cached poster paths (single batch query)
    imdb_ids = [it["imdb_id"] for it in items if it.get("imdb_id")]
    poster_map = db.get_posters_batch(imdb_ids)
    for it in items:
        it["poster_path"] = poster_map.get(it["imdb_id"])
    return jsonify(items=items)


@app.get("/ui/api/library/series-episodes")
def ui_api_library_series_episodes():
    """Return available episodes per series with wanted info."""
    db.reconcile_wanted_episodes()
    import re as _re
    from pathlib import Path as _Path
    _EP_RE = _re.compile(r'[Ss](\d{1,4})[Ee](\d{1,4})(?!\d)')
    series_dir = _Path(cfg.MEDIA_PATH) / "series"

    folder_imdb = db.get_series_folder_imdb_map()

    all_monitored = db.get_all_monitored_series()
    mon_by_title: dict[str, dict] = {}
    for s in all_monitored:
        mon_by_title[s["title"].lower()] = s

    wanted_eps = db.get_all_wanted_episodes()
    wanted_by_imdb: dict[str, list[dict]] = {}
    for ep in wanted_eps:
        if ep.get("status") != "wanted":
            continue
        wanted_by_imdb.setdefault(ep["imdb_id"], []).append(ep)

    all_eps_by_imdb: dict[str, list[dict]] = {}
    for ep in wanted_eps:
        all_eps_by_imdb.setdefault(ep["imdb_id"], []).append(ep)

    out = []
    if not series_dir.is_dir():
        return jsonify(series=[])
    for show in sorted(series_dir.iterdir()):
        if not show.is_dir():
            continue
        seasons_map: dict[int, list[int]] = {}
        for season_dir in sorted(show.iterdir()):
            if not season_dir.is_dir():
                continue
            try:
                s_num = int("".join(c for c in season_dir.name if c.isdigit()))
            except ValueError:
                continue
            episodes = []
            for strm in sorted(season_dir.glob("*.strm")):
                m = _EP_RE.search(strm.stem)
                if m:
                    episodes.append(int(m.group(2)))
            if episodes:
                seasons_map[s_num] = sorted(set(episodes))

        folder_lower = show.name.lower()
        clean = _re.sub(r'\s*\(\d{4}\)\s*$', '', folder_lower)

        imdb_id = folder_imdb.get(folder_lower) or folder_imdb.get(clean)
        if not imdb_id:
            mon = mon_by_title.get(folder_lower) or mon_by_title.get(clean)
            if not mon:
                for title, s in mon_by_title.items():
                    if title.startswith(clean) or clean.startswith(title):
                        mon = s
                        break
            imdb_id = mon["imdb_id"] if mon else None

        missing_eps = wanted_by_imdb.get(imdb_id, []) if imdb_id else []
        missing = [{"season": ep["season"], "episode": ep["episode"]} for ep in missing_eps]

        for m in missing:
            if m["season"] not in seasons_map:
                seasons_map[m["season"]] = []

        season_years: dict[int, str] = {}
        if imdb_id and imdb_id in all_eps_by_imdb:
            for ep in all_eps_by_imdb[imdb_id]:
                s = ep["season"]
                ad = ep.get("air_date") or ""
                if ad and s not in season_years:
                    season_years[s] = ad[:4]

        seasons = [
            {"season": s, "episodes": eps, "year": season_years.get(s, "")}
            for s, eps in sorted(seasons_map.items())
        ]

        if seasons or missing:
            out.append({
                "title": show.name,
                "imdb_id": imdb_id,
                "seasons": seasons,
                "missing": missing,
            })
    return jsonify(series=out)


@app.get("/ui/api/torbox-quota")
@auth.require_role("admin")
def ui_api_torbox_quota():
    """createtorrent usage in the last hour, broken down by reason  -  explains
    why TorBox 429 rate limits are being hit."""
    return jsonify(torbox.createtorrent_usage())


@app.get("/ui/api/session")
def ui_api_session():
    """Current session info: who am I, what role, do I have auto_approve."""
    rec = auth.current_user_record()
    if not rec:
        return jsonify(authenticated=False, user=None)
    import settings as _settings
    user: dict = {
        "id": rec.get("id"),
        "username": rec.get("username"),
        "role": rec.get("role"),
        "auto_approve": bool(rec.get("auto_approve")),
        "region": rec.get("region", "NL"),
        "library_click_jellyfin": bool(rec.get("library_click_jellyfin")),
        "discover_language_include": rec.get("discover_language_include") or "",
        "discover_language_exclude": rec.get("discover_language_exclude") or "",
    }
    user.update(plugin_loader.session_fields(rec))
    jellyfin_url = (_settings.get("JELLYFIN_URL") or cfg.JELLYFIN_URL or "").rstrip("/")
    return jsonify(authenticated=True, user=user, jellyfin_url=jellyfin_url or None)


@app.get("/ui/api/plugins")
def ui_api_plugins():
    return jsonify(plugins=plugin_loader.loaded_plugins())


@app.get("/ui/api/users")
def ui_api_users():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    return jsonify(users=db.list_users())


@app.post("/ui/api/users/create")
@auth.require_role("admin")
def ui_api_users_create():
    import settings as _settings
    # Bootstrap: only allow unauthenticated first-admin creation when no users exist AND
    # SETUP_COMPLETE has never been set. This prevents re-opening the window if all
    # users are somehow deleted after initial setup.
    setup_done = bool(_settings.get("SETUP_COMPLETE", False))
    if db.user_count() == 0 and not setup_done:
        p = request.get_json(silent=True) or {}
        username = (p.get("username") or "").strip()
        password = p.get("password") or ""
        if not username or len(password) < 4:
            return jsonify(error="username + password (≥4 chars) required"), 400
        try:
            uid = auth.create_user_account(username, password, role="admin",
                                            auto_approve=True)
            _settings.set("SETUP_COMPLETE", True)
            log.info("Bootstrap: first admin '%s' created, setup_complete=true", username)
            return jsonify(ok=True, user_id=uid, message="first admin created")
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    p = request.get_json(silent=True) or {}
    username = (p.get("username") or "").strip()
    password = p.get("password") or ""
    role = p.get("role") or "user"
    auto = bool(p.get("auto_approve"))
    if not username or len(password) < 4:
        return jsonify(error="username + password (≥4 chars) required"), 400
    try:
        uid = auth.create_user_account(username, password, role=role, auto_approve=auto)
        return jsonify(ok=True, user_id=uid)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.post("/ui/api/users/<int:user_id>/update")
@auth.require_role("admin")
def ui_api_users_update(user_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    p = request.get_json(silent=True) or {}
    fields: dict = {}
    if "role" in p: fields["role"] = p["role"]
    if "quota_monthly" in p: fields["quota_monthly"] = int(p["quota_monthly"])
    if "auto_approve" in p: fields["auto_approve"] = 1 if p["auto_approve"] else 0
    if "enabled" in p: fields["enabled"] = 1 if p["enabled"] else 0
    if "region" in p: fields["region"] = str(p["region"]).upper()[:5]
    for field in plugin_loader.user_fields():
        if field in p: fields[field] = 1 if p[field] else 0
    if p.get("password"):
        if len(p["password"]) < 4:
            return jsonify(error="password too short"), 400
        fields["password_hash"] = auth.hash_password(p["password"])
    db.update_user(user_id, **fields)
    return jsonify(ok=True)


@app.post("/ui/api/me/plugin-fields")
@auth.require_auth
def ui_api_me_plugin_fields():
    """Edit explicitly self-service boolean plugin preferences on this account."""
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True)
    if not isinstance(p, dict) or not p:
        return jsonify(error="non-empty plugin fields object required"), 400
    allowed = set(plugin_loader.self_editable_user_fields())
    if set(p) - allowed or any(type(value) is not bool for value in p.values()):
        return jsonify(error="unsupported plugin fields or values"), 400
    fields = {key: int(value) for key, value in p.items()}
    db.update_user(rec["id"], **fields)
    return jsonify(ok=True)


@app.post("/ui/api/me/region")
@auth.require_auth
def ui_api_me_region():
    """Let users change their own region."""
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True) or {}
    region = str(p.get("region", "")).upper().strip()[:5]
    if not region:
        return jsonify(error="region required"), 400
    db.update_user(rec["id"], region=region)
    return jsonify(ok=True, region=region)


@app.post("/ui/api/me/preferences")
@auth.require_auth
def ui_api_me_preferences():
    """Let users update their own UI preferences."""
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True) or {}
    _BOOL_FIELDS = {"library_click_jellyfin"}
    _TEXT_FIELDS = {"discover_language_include", "discover_language_exclude"}
    fields = {}
    for k, v in p.items():
        if k in _BOOL_FIELDS:
            fields[k] = 1 if v else 0
        elif k in _TEXT_FIELDS:
            fields[k] = ",".join(l.strip().lower() for l in str(v or "").split(",") if l.strip())
    if not fields:
        return jsonify(error="no valid fields"), 400
    db.update_user(rec["id"], **fields)
    return jsonify(ok=True)


## Trakt OAuth/sync/watched/scrobble routes live in plugins/trakt/routes.py
## (a pre-existing plugin - see PLUGIN_META in plugins/trakt/__init__.py).


@app.get("/ui/api/mdblist/status")
@auth.require_auth
def ui_api_mdblist_status():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    import mdblist
    return jsonify(
        connected=mdblist.is_configured(rec),
        list_ids=rec.get("mdblist_list_ids") or "",
    )


@app.post("/ui/api/mdblist/connect")
@auth.require_auth
def ui_api_mdblist_connect():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True) or {}
    api_key = (p.get("api_key") or "").strip()
    if not api_key:
        return jsonify(error="api_key required"), 400
    db.update_user(rec["id"], mdblist_api_key=api_key)
    return jsonify(ok=True)


@app.post("/ui/api/mdblist/disconnect")
@auth.require_auth
def ui_api_mdblist_disconnect():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    db.update_user(rec["id"], mdblist_api_key="", mdblist_list_ids="")
    return jsonify(ok=True)


@app.get("/ui/api/mdblist/lists")
@auth.require_auth
def ui_api_mdblist_lists():
    rec = auth.current_user_record()
    if not rec or not rec.get("mdblist_api_key"):
        return jsonify(error="MDBList not connected"), 400
    import mdblist
    try:
        return jsonify(lists=mdblist.get_user_lists(rec["mdblist_api_key"]))
    except mdblist.MDBListUnavailable:
        return jsonify(error="MDBList lists unavailable"), 503


@app.post("/ui/api/mdblist/lists")
@auth.require_auth
def ui_api_mdblist_set_lists():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    p = request.get_json(silent=True) or {}
    list_ids = p.get("list_ids")
    if not isinstance(list_ids, list):
        return jsonify(error="list_ids must be a list"), 400
    db.update_user(rec["id"], mdblist_list_ids=",".join(str(i) for i in list_ids))
    return jsonify(ok=True)


@app.post("/ui/api/mdblist/sync")
@auth.require_auth
def ui_api_mdblist_sync():
    rec = auth.current_user_record()
    if not rec:
        return jsonify(error="not authenticated"), 401
    import mdblist
    added = mdblist.sync_auto_request(rec)
    return jsonify(ok=True, added=added)


# Cache Jellyfin item IDs: imdb_id -> jellyfin_item_id (or None if not found).
# TTL keeps the cache from going stale across library churn; cap keeps memory
# bounded even if the dashboard is left open against a large library.
_jellyfin_item_cache: "_cachetools.TTLCache[str, str | None]" = _cachetools.TTLCache(
    maxsize=20000, ttl=3600,
)


@app.get("/ui/api/jellyfin/item")
@auth.require_auth
def ui_api_jellyfin_item():
    """Look up Jellyfin item ID for a given IMDB id. Result is cached in memory."""
    import settings as _settings
    imdb_id = request.args.get("imdb_id", "").strip()
    if not imdb_id:
        return jsonify(error="imdb_id required"), 400
    if imdb_id in _jellyfin_item_cache:
        jid = _jellyfin_item_cache[imdb_id]
        jurl = (_settings.get("JELLYFIN_URL") or cfg.JELLYFIN_URL or "").rstrip("/")
        return jsonify(jellyfin_id=jid, jellyfin_url=jurl or None)
    jurl = (_settings.get("JELLYFIN_URL") or cfg.JELLYFIN_URL or "").rstrip("/")
    jkey = _settings.get("JELLYFIN_API_KEY") or cfg.JELLYFIN_API_KEY or ""
    if not jurl or not jkey:
        return jsonify(jellyfin_id=None, jellyfin_url=None)
    try:
        import requests as _req
        resp = _req.get(
            f"{jurl}/Items",
            params={"AnyProviderIdEquals": f"imdb.{imdb_id}", "includeItemTypes": "Movie,Series"},
            headers=jellyfin.auth_header(jkey),
            timeout=5,
        )
        resp.raise_for_status()
        items = (resp.json() or {}).get("Items") or []
        jid = items[0]["Id"] if items else None
    except Exception as exc:
        log.debug("Jellyfin item lookup %s failed: %s", imdb_id, exc)
        return jsonify(jellyfin_id=None, jellyfin_url=jurl or None)
    _jellyfin_item_cache[imdb_id] = jid
    return jsonify(jellyfin_id=jid, jellyfin_url=jurl or None)


@app.get("/ui/api/jellyfin/items")
@auth.require_auth
def ui_api_jellyfin_items():
    """Build imdb_id -> jellyfin_id map by fetching the full Jellyfin library once.
    Cached in memory; returns {jellyfin_url, items: {imdb_id: jellyfin_id_or_null}}."""
    import settings as _settings
    raw = request.args.get("imdb_ids", "").strip()
    if not raw:
        return jsonify(jellyfin_url=None, items={})
    want = {x.strip() for x in raw.split(",") if x.strip()}
    jurl = (_settings.get("JELLYFIN_URL") or cfg.JELLYFIN_URL or "").rstrip("/")
    jkey = _settings.get("JELLYFIN_API_KEY") or cfg.JELLYFIN_API_KEY or ""
    # Serve fully from cache when all requested IDs are already known
    if want.issubset(_jellyfin_item_cache):
        return jsonify(jellyfin_url=jurl or None,
                       items={iid: _jellyfin_item_cache[iid] for iid in want})
    if jurl and jkey:
        try:
            import requests as _req
            # Fetch ALL movies+series from Jellyfin with their provider IDs in one call.
            # Jellyfin does not support filtering by multiple IMDb IDs simultaneously,
            # so we pull the whole library and match locally.
            resp = _req.get(
                f"{jurl}/Items",
                params={
                    "includeItemTypes": "Movie,Series",
                    "Fields": "ProviderIds",
                    "Recursive": "true",
                    "Limit": 10000,
                },
                headers=jellyfin.auth_header(jkey),
                timeout=15,
            )
            resp.raise_for_status()
            for it in (resp.json() or {}).get("Items") or []:
                iid = (it.get("ProviderIds") or {}).get("Imdb") or ""
                if iid:
                    _jellyfin_item_cache[iid] = it["Id"]
        except Exception as exc:
            log.debug("Jellyfin batch lookup failed: %s", exc)
    return jsonify(jellyfin_url=jurl or None,
                   items={iid: _jellyfin_item_cache.get(iid) for iid in want})


@app.get("/ui/api/spore-minfo/<token>")
@auth.require_role("admin")
def spore_minfo_api(token: str):
    """Return .minfo sidecar data for a token as plain text key=value pairs.

    Used by the Plex transcoder wrapper when playing .strm files (no .minfo
    file path is known from the URL alone, so the wrapper fetches it here).
    No auth required: only token=hex is returned, no secrets.
    """
    item = db.get_virtual_item(token)
    if not item or not item.get("strm_path"):
        return f"token={token}\n", 404, {"Content-Type": "text/plain"}
    from pathlib import Path as _Path
    strm_path = _Path(item["strm_path"])
    minfo_path = strm_generator._spore_stub_dir(strm_path) / (strm_path.stem + ".minfo")
    if minfo_path.exists():
        try:
            return minfo_path.read_text(encoding="utf-8"), 200, {"Content-Type": "text/plain"}
        except Exception:
            pass
    return f"token={token}\n", 200, {"Content-Type": "text/plain"}


@app.post("/ui/api/backfill-nfo")
@auth.require_auth
@auth.require_role("admin")
def ui_api_backfill_nfo():
    """Add/update <fileinfo><streamdetails> in all existing NFO files.

    For items with probed audio tracks: uses real codec/language data.
    For unprobed items: uses quality-based defaults (hevc/h264, EAC3 6ch).
    Safe to run multiple times. Triggers a Plex library refresh afterward if
    PLEX_URL and PLEX_TOKEN are configured.
    """
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    result = strm_generator.backfill_nfo_streamdetails()
    return jsonify(result)


@app.get("/ui/api/tmdb/find")
@auth.require_auth
def ui_api_tmdb_find():
    """Resolve imdb_id to tmdb_id + media_type via TMDB /find endpoint."""
    imdb_id = request.args.get("imdb_id", "").strip()
    if not imdb_id:
        return jsonify(tmdb_id=None, media_type=None)
    # Check DB first
    with db._connect() as conn:
        row = conn.execute(
            "SELECT tmdb_id, media_type FROM requests WHERE imdb_id=? AND tmdb_id IS NOT NULL LIMIT 1",
            (imdb_id,),
        ).fetchone()
    if row:
        return jsonify(tmdb_id=row["tmdb_id"], media_type=row["media_type"])
    try:
        data = tmdb._get(f"/find/{imdb_id}", params={"external_source": "imdb_id"})
        movie_results = data.get("movie_results") or []
        tv_results    = data.get("tv_results") or []
        if movie_results:
            return jsonify(tmdb_id=movie_results[0]["id"], media_type="movie")
        if tv_results:
            return jsonify(tmdb_id=tv_results[0]["id"], media_type="tv")
    except Exception as exc:
        log.debug("TMDB find %s failed: %s", imdb_id, exc)
    return jsonify(tmdb_id=None, media_type=None)


@app.post("/ui/api/users/<int:user_id>/delete")
def ui_api_users_delete(user_id: int):
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    db.delete_user(user_id)
    return jsonify(ok=True)


# ── Auto-add now (trigger immediately) ───────────────────────────────────────

@app.post("/ui/api/auto-add-now")
@auth.require_role("admin")
def ui_api_auto_add_now():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    threading.Thread(target=trending.run, name="auto-add-manual", daemon=True).start()
    return jsonify(ok=True, message="auto-add started in background")


# ── Radarr / Sonarr import ───────────────────────────────────────────────────

@app.get("/ui/api/arr-import/status")
def ui_api_arr_import_status():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    import arr_import
    return jsonify(arr_import.get_status())


@app.post("/ui/api/arr-import/radarr")
@auth.require_role("admin")
def ui_api_arr_import_radarr():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    import arr_import
    only_monitored = (request.get_json(silent=True) or {}).get("only_monitored", True)
    threading.Thread(target=arr_import.import_radarr,
                      kwargs={"only_monitored": only_monitored},
                      name="radarr-import", daemon=True).start()
    return jsonify(ok=True)


@app.post("/ui/api/arr-import/sonarr")
@auth.require_role("admin")
def ui_api_arr_import_sonarr():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    import arr_import
    only_monitored = (request.get_json(silent=True) or {}).get("only_monitored", True)
    threading.Thread(target=arr_import.import_sonarr,
                      kwargs={"only_monitored": only_monitored},
                      name="sonarr-import", daemon=True).start()
    return jsonify(ok=True)


@app.post("/ui/api/arr-import/test-radarr")
@auth.require_role("admin")
def ui_api_arr_import_test_radarr():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    p = request.get_json(silent=True) or {}
    url = p.get("url") or _settings_mod.get("RADARR_URL", cfg.RADARR_URL)
    key = p.get("api_key") or _settings_mod.get("RADARR_API_KEY", cfg.RADARR_API_KEY)
    if not url or not key:
        return jsonify(ok=False, error="url + api_key required"), 400
    import radarr
    return jsonify(ok=radarr.ping(url, key))


@app.post("/ui/api/arr-import/test-sonarr")
@auth.require_role("admin")
def ui_api_arr_import_test_sonarr():
    if not auth.is_admin():
        return jsonify(error="admin required"), 403
    p = request.get_json(silent=True) or {}
    url = p.get("url") or _settings_mod.get("SONARR_URL", cfg.SONARR_URL)
    key = p.get("api_key") or _settings_mod.get("SONARR_API_KEY", cfg.SONARR_API_KEY)
    if not url or not key:
        return jsonify(ok=False, error="url + api_key required"), 400
    import sonarr
    return jsonify(ok=sonarr.ping(url, key))


# ── Modern SPA (React + Vite) served at /app/* ───────────────────────────────

import os as _os
from flask import send_from_directory as _send

_SPA_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "static", "app")
_SPA_ASSET_DIR = _os.path.join(_SPA_DIR, "assets")


def _spa_index():
    """Serve the SPA index with a fresh CSRF meta tag injected.
    Falls back to a friendly message if the build is missing."""
    index_path = _os.path.join(_SPA_DIR, "index.html")
    if not _os.path.exists(index_path):
        return (
            "<h1>Mycelium SPA not built</h1>"
            "<p>Run <code>cd frontend && npm install && npm run build</code> "
            "or rebuild the Docker image. The classic UI is at "
            "<a href='/admin'>/admin</a>.</p>"
        ), 503
    with open(index_path, encoding="utf-8") as f:
        html = f.read()
    token = generate_csrf()
    html = html.replace(
        '<meta name="csrf-token" content="" />',
        f'<meta name="csrf-token" content="{token}" />',
    )
    html = html.replace(
        '<meta name="app-branding" content="" />',
        render_template("branding_head.html"),
    )
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.get("/")
def root_index():
    import settings as _settings
    if LITE_MODE:
        return redirect(url_for("ui_dashboard"))
    if not _settings.get("SETUP_COMPLETE", False):
        return redirect(url_for("setup_wizard"))
    return _spa_index()


@app.get("/app")
@app.get("/app/")
def app_root():
    return _spa_index()


@app.get("/app/assets/<path:filename>")
def app_assets(filename: str):
    return _send(_SPA_ASSET_DIR, filename)


@app.get("/app/<path:subpath>")
def app_catchall(subpath: str):
    full = _os.path.join(_SPA_DIR, subpath)
    if _os.path.isfile(full):
        return _send(_SPA_DIR, subpath)
    return _spa_index()


@app.get("/assets/<path:filename>")
def root_assets(filename: str):
    return _send(_SPA_ASSET_DIR, filename)


_DOCS_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "docs")

@app.get("/docs/<path:filename>")
def docs_file(filename: str):
    return _send(_DOCS_DIR, filename)


@app.get("/<path:subpath>")
def root_catchall(subpath: str):
    full = _os.path.join(_SPA_DIR, subpath)
    if _os.path.isfile(full):
        return _send(_SPA_DIR, subpath)
    return _spa_index()


@app.route(
    f"{cfg.WEBDAV_PATH_PREFIX}/",
    defaults={"path_suffix": ""},
    methods=_WEBDAV_METHODS,
)
@app.route(
    f"{cfg.WEBDAV_PATH_PREFIX}/<path:path_suffix>",
    methods=_WEBDAV_METHODS,
)
def webdav_handler(path_suffix: str):
    return webdav.dispatch(path_suffix)


if __name__ == "__main__":
    log.info("Starting Mycelium on %s:%d", LISTEN_HOST, LISTEN_PORT)
    app.run(host=LISTEN_HOST, port=LISTEN_PORT)
