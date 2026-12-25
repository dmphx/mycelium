import logging
import sqlite3
import threading
from contextlib import contextmanager

from config import DB_PATH

log = logging.getLogger(__name__)

# Thread-local connection cache: one open SQLite handle per thread, reused for
# the lifetime of the thread. Eliminates the open/close churn on every query
# under heavy load (dashboard polling + scheduler + webhooks running together).
_tls = threading.local()
_MAX_ENRICHMENT_ATTEMPTS = 5


def _raw_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _thread_conn() -> sqlite3.Connection:
    conn = getattr(_tls, "conn", None)
    if conn is None:
        conn = _raw_connect()
        _tls.conn = conn
    return conn


@contextmanager
def _connect():
    """Yield a per-thread sqlite3 connection.

    The connection is configured with isolation_level=None (autocommit), so
    every individual `execute` is its own implicit transaction. Wrapping a
    block of these in `with _connect() as conn:` does NOT make them
    atomic; an exception halfway through leaves earlier statements
    committed and only the in-flight statement uncommitted. For genuinely
    atomic multi-statement operations, open an explicit transaction with
    `conn.execute("BEGIN")` / `COMMIT` and handle rollback locally.

    The connection is deliberately not closed on exit; it lives for the
    thread's lifetime (see _thread_conn).
    """
    yield _thread_conn()

_DDL = """
CREATE TABLE IF NOT EXISTS requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    title       TEXT    NOT NULL,
    imdb_id     TEXT    NOT NULL UNIQUE,
    media_type  TEXT    NOT NULL,
    seasons     TEXT,
    status      TEXT    NOT NULL DEFAULT 'pending',
    quality     TEXT,
    source      TEXT,
    info_hash   TEXT,
    error       TEXT,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS monitored_series (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    imdb_id      TEXT    NOT NULL UNIQUE,
    tmdb_id      INTEGER,
    title        TEXT    NOT NULL,
    seasons      TEXT,
    status       TEXT    NOT NULL DEFAULT 'active',
    last_checked TEXT,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS wanted_episodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    imdb_id         TEXT    NOT NULL,
    tmdb_id         INTEGER,
    title           TEXT    NOT NULL,
    season          INTEGER NOT NULL,
    episode         INTEGER NOT NULL,
    air_date        TEXT,
    status          TEXT    NOT NULL DEFAULT 'wanted',
    attempt_count   INTEGER NOT NULL DEFAULT 0,
    first_attempted TEXT,
    last_attempted  TEXT,
    UNIQUE(imdb_id, season, episode)
);

CREATE TABLE IF NOT EXISTS media_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    imdb_id          TEXT    NOT NULL,
    title            TEXT    NOT NULL,
    media_type       TEXT    NOT NULL DEFAULT 'movie',
    seerr_request_id INTEGER,
    requested_by     TEXT,
    requested_at     TEXT,
    status           TEXT    NOT NULL DEFAULT 'pending',
    strm_found       INTEGER NOT NULL DEFAULT 0,
    last_checked     TEXT,
    UNIQUE(imdb_id, media_type)
);

CREATE TABLE IF NOT EXISTS cleanup_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    scanned     INTEGER NOT NULL DEFAULT 0,
    repaired    INTEGER NOT NULL DEFAULT 0,
    deleted     INTEGER NOT NULL DEFAULT 0,
    unfixable   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS maintenance_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    source      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'running',
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    duration_seconds REAL,
    result_json TEXT NOT NULL DEFAULT '{}',
    note_code   TEXT
);
CREATE INDEX IF NOT EXISTS idx_maintenance_runs_job
    ON maintenance_runs(job_id, id DESC);

CREATE TABLE IF NOT EXISTS activity_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event       TEXT    NOT NULL,
    title       TEXT,
    message     TEXT,
    success     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS poster_cache (
    imdb_id     TEXT    PRIMARY KEY,
    poster_path TEXT,
    cached_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS virtual_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    token        TEXT    NOT NULL UNIQUE,
    info_hash    TEXT    NOT NULL,
    magnet       TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    media_type   TEXT    NOT NULL,
    strm_path    TEXT,
    torbox_id    INTEGER,
    file_id      INTEGER,
    last_played  TEXT,
    play_count   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS media_enrichment_queue (
    token             TEXT PRIMARY KEY,
    info_hash         TEXT NOT NULL,
    imdb_id           TEXT,
    tmdb_id           INTEGER,
    title             TEXT NOT NULL,
    media_type        TEXT NOT NULL,
    season            INTEGER,
    episode           INTEGER,
    year              INTEGER,
    priority          INTEGER NOT NULL DEFAULT 100,
    reason            TEXT NOT NULL DEFAULT 'playback',
    state             TEXT NOT NULL DEFAULT 'queued',
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    next_attempt_at   TEXT,
    lease_id          TEXT,
    lease_expires_at  TEXT,
    plex_rating_key   TEXT,
    evidence_json     TEXT,
    quarantine_batch  TEXT,
    quarantine_previous_state TEXT,
    quarantined_at    TEXT,
    dead_lettered_at  TEXT,
    queued_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    started_at        TEXT,
    completed_at      TEXT,
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS plex_playback_events (
    event_id        TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    rating_key      TEXT NOT NULL,
    player_id       TEXT,
    token           TEXT,
    first_seen_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_seen_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_view_offset_ms INTEGER,
    last_progress_at TEXT,
    queued_at       TEXT
);

CREATE TABLE IF NOT EXISTS keep_ready (
    token         TEXT PRIMARY KEY,
    info_hash     TEXT NOT NULL,
    reason        TEXT NOT NULL,
    listed        INTEGER NOT NULL DEFAULT 1,
    listed_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    state         TEXT NOT NULL DEFAULT 'listed',
    torbox_id     INTEGER,
    last_add_at   TEXT
);

CREATE TABLE IF NOT EXISTS failed_hashes (
    info_hash      TEXT    PRIMARY KEY,
    fail_count     INTEGER NOT NULL DEFAULT 1,
    last_error     TEXT,
    last_attempt   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key       TEXT    NOT NULL UNIQUE,
    received_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS retry_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    imdb_id         TEXT    NOT NULL,
    title           TEXT    NOT NULL,
    media_type      TEXT    NOT NULL,
    seasons         TEXT,
    attempt         INTEGER NOT NULL DEFAULT 0,
    next_retry_at   TEXT    NOT NULL,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS show_quality_override (
    imdb_id              TEXT    PRIMARY KEY,
    quality_preference   TEXT,
    allow_4k             INTEGER,
    prefer_hevc          INTEGER,
    notes                TEXT,
    created_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS metric_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    metric        TEXT    NOT NULL,
    label         TEXT,
    value_int     INTEGER,
    value_real    REAL,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT    PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS repair_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    cleanup_run_id  INTEGER NOT NULL REFERENCES cleanup_runs(id),
    path            TEXT    NOT NULL,
    title           TEXT,
    media_type      TEXT,
    old_torrent_id  TEXT,
    new_info_hash   TEXT,
    status          TEXT    NOT NULL DEFAULT 'unknown',
    reason          TEXT,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_requests_imdb_unique ON requests(imdb_id);
CREATE INDEX IF NOT EXISTS idx_requests_status_created    ON requests(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_monitored_series_status    ON monitored_series(status);
CREATE INDEX IF NOT EXISTS idx_wanted_status_attempts     ON wanted_episodes(status, attempt_count);
CREATE INDEX IF NOT EXISTS idx_wanted_imdb                ON wanted_episodes(imdb_id);
CREATE INDEX IF NOT EXISTS idx_media_items_status         ON media_items(status);
CREATE INDEX IF NOT EXISTS idx_failed_hashes_failcount    ON failed_hashes(fail_count);
CREATE INDEX IF NOT EXISTS idx_virtual_items_torbox       ON virtual_items(torbox_id);
CREATE INDEX IF NOT EXISTS idx_virtual_items_lastplayed   ON virtual_items(last_played);
CREATE INDEX IF NOT EXISTS idx_enrichment_state_priority  ON media_enrichment_queue(state, priority, queued_at);
CREATE INDEX IF NOT EXISTS idx_enrichment_series_season   ON media_enrichment_queue(imdb_id, season, state);
CREATE INDEX IF NOT EXISTS idx_plex_playback_last_seen     ON plex_playback_events(last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_metric_events_metric_time  ON metric_events(metric, created_at);
CREATE INDEX IF NOT EXISTS idx_metric_events_created      ON metric_events(created_at);
CREATE INDEX IF NOT EXISTS idx_activity_log_created       ON activity_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_webhook_events_received    ON webhook_events(received_at);
CREATE INDEX IF NOT EXISTS idx_retry_queue_next           ON retry_queue(next_retry_at);
CREATE INDEX IF NOT EXISTS idx_repair_items_run           ON repair_items(cleanup_run_id, created_at DESC);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'user',
    quota_monthly INTEGER NOT NULL DEFAULT 0,
    auto_approve  INTEGER NOT NULL DEFAULT 0,
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_login    TEXT
);

CREATE TABLE IF NOT EXISTS watchlist (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    imdb_id     TEXT    NOT NULL,
    tmdb_id     INTEGER,
    media_type  TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    poster_path TEXT,
    added_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    UNIQUE(user_id, imdb_id, media_type)
);

CREATE TABLE IF NOT EXISTS user_requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    imdb_id      TEXT    NOT NULL,
    tmdb_id      INTEGER,
    media_type   TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    seasons      TEXT,
    status       TEXT    NOT NULL DEFAULT 'pending',
    reviewed_by  INTEGER,
    reviewed_at  TEXT,
    note         TEXT,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE TABLE IF NOT EXISTS external_identities (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    provider     TEXT    NOT NULL,
    server_id    TEXT    NOT NULL,
    subject      TEXT    NOT NULL,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    display_name TEXT    NOT NULL DEFAULT '',
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_login   TEXT,
    UNIQUE(provider, server_id, subject),
    UNIQUE(provider, server_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_users_username             ON users(username);
CREATE INDEX IF NOT EXISTS idx_watchlist_user             ON watchlist(user_id);
CREATE INDEX IF NOT EXISTS idx_user_requests_user_status  ON user_requests(user_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_user_requests_status       ON user_requests(status, created_at DESC);

CREATE TABLE IF NOT EXISTS wanted_movies (
    imdb_id      TEXT    PRIMARY KEY,
    tmdb_id      INTEGER,
    title        TEXT    NOT NULL,
    reason       TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    added_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_checked TEXT
);

CREATE TABLE IF NOT EXISTS playability_state (
    content_key          TEXT    PRIMARY KEY,
    status               TEXT    NOT NULL DEFAULT 'unknown',
    last_ok_provider     TEXT,
    last_ok_at           TEXT,
    last_fail_reason     TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_playability_status ON playability_state(status, updated_at);

CREATE TABLE IF NOT EXISTS createtorrent_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL    NOT NULL,
    reason    TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_createtorrent_ts ON createtorrent_log(ts);

CREATE TABLE IF NOT EXISTS search_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    content_key    TEXT    NOT NULL,
    title          TEXT,
    media_type     TEXT    NOT NULL,
    season         INTEGER,
    episode        INTEGER,
    trigger_name   TEXT    NOT NULL DEFAULT 'unknown',
    status         TEXT    NOT NULL DEFAULT 'running',
    sources_json   TEXT,
    counts_json    TEXT,
    chosen_hash    TEXT,
    chosen_source  TEXT,
    error          TEXT,
    started_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    finished_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_search_runs_content_time
    ON search_runs(content_key, started_at DESC);

CREATE TABLE IF NOT EXISTS episode_selection_outcomes (
    run_id INTEGER NOT NULL,
    content_key TEXT NOT NULL,
    info_hash TEXT NOT NULL,
    protocol TEXT NOT NULL,
    outcome TEXT NOT NULL,
    file_proof TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')),
    PRIMARY KEY (run_id, info_hash, protocol)
);

CREATE TABLE IF NOT EXISTS source_query_stats (
    source          TEXT    PRIMARY KEY,
    query_count     INTEGER NOT NULL DEFAULT 0,
    success_count   INTEGER NOT NULL DEFAULT 0,
    result_count    INTEGER NOT NULL DEFAULT 0,
    error_count     INTEGER NOT NULL DEFAULT 0,
    total_latency   REAL    NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    last_queried    TEXT,
    last_success    TEXT
);

CREATE TABLE IF NOT EXISTS release_candidates (
    content_key     TEXT    NOT NULL,
    info_hash       TEXT    NOT NULL,
    protocol        TEXT    NOT NULL DEFAULT 'torrent',
    magnet          TEXT,
    nzb_url         TEXT,
    title           TEXT,
    source          TEXT,
    quality         TEXT,
    size_gb         REAL,
    seeders         INTEGER,
    rank_order      INTEGER,
    cached_provider TEXT,
    state           TEXT    NOT NULL DEFAULT 'candidate',
    reject_reason   TEXT,
    file_id         INTEGER,
    file_name       TEXT,
    first_seen      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_seen       TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    last_tried      TEXT,
    PRIMARY KEY (content_key, info_hash, protocol)
);

CREATE INDEX IF NOT EXISTS idx_release_candidates_ready
    ON release_candidates(content_key, state, rank_order, last_seen DESC);

CREATE TABLE IF NOT EXISTS identity_repairs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    token          TEXT    NOT NULL,
    old_imdb_id    TEXT,
    new_imdb_id    TEXT,
    old_season     INTEGER,
    new_season     INTEGER,
    old_episode    INTEGER,
    new_episode    INTEGER,
    method         TEXT    NOT NULL,
    confidence     REAL    NOT NULL,
    status         TEXT    NOT NULL,
    detail         TEXT,
    created_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_identity_repairs_token_time
    ON identity_repairs(token, created_at DESC);

CREATE TABLE IF NOT EXISTS provider_cache_status (
    provider       TEXT    NOT NULL,
    info_hash      TEXT    NOT NULL,
    cached         INTEGER NOT NULL,
    checked_at     TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    expires_at     TEXT    NOT NULL,
    PRIMARY KEY (provider, info_hash)
);

CREATE INDEX IF NOT EXISTS idx_provider_cache_expiry
    ON provider_cache_status(provider, expires_at);
"""


def init() -> None:
    # PRAGMAs are applied in _raw_connect() on every new thread-local connection.
    with _connect() as conn:
        for stmt in _DDL.split(";"):
            stmt = stmt.strip()
            if stmt:
                conn.execute(stmt)
        _dedup_requests(conn)
        import request_intents
        request_intents.init_schema(conn)
        import integration_auth
        integration_auth.init_schema(conn)
        import integration_personalization
        integration_personalization.init_schema(conn)
        import integration_watchlist_overlay
        integration_watchlist_overlay.init_schema(conn)
        import request_preparation_tokens
        request_preparation_tokens.init_schema(conn)
        import native_request_scopes
        native_request_scopes.init_schema(conn)
        import native_request_dispatch
        native_request_dispatch.init_schema(conn)
        conn.commit()
    _migrate()
    integrity_check()


def _dedup_requests(conn) -> None:
    """Remove duplicate imdb_id rows before the UNIQUE index is created.

    Skipped on a fresh DB where the table doesn't exist yet; the dedup pass
    is only meaningful when migrating from a pre-UNIQUE schema.
    """
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='requests'"
    ).fetchone()
    if not has_table:
        return
    dupes = conn.execute(
        "SELECT imdb_id, COUNT(*) AS cnt FROM requests "
        "GROUP BY imdb_id HAVING cnt > 1"
    ).fetchall()
    if not dupes:
        return
    for row in dupes:
        ids = conn.execute(
            "SELECT id FROM requests WHERE imdb_id=? ORDER BY created_at DESC",
            (row["imdb_id"],),
        ).fetchall()
        keep = ids[0]["id"]
        conn.execute(
            "DELETE FROM requests WHERE imdb_id=? AND id!=?",
            (row["imdb_id"], keep),
        )
    conn.commit()
    log.info("Dedup: removed duplicates for %d imdb_id(s) in requests", len(dupes))


def _migrate() -> None:
    """Lightweight additive migrations for columns added after first release."""
    with _connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(monitored_series)")}
        if "monitor_mode" not in cols:
            conn.execute("ALTER TABLE monitored_series ADD COLUMN monitor_mode TEXT NOT NULL DEFAULT 'all'")
            log.info("Migration: added monitored_series.monitor_mode")
        if "added_at_date" not in cols:
            conn.execute("ALTER TABLE monitored_series ADD COLUMN added_at_date TEXT")
            log.info("Migration: added monitored_series.added_at_date")
        if "future_from" not in cols:
            # A selected row that also monitors every other season from this date. NULL: it does not.
            conn.execute("ALTER TABLE monitored_series ADD COLUMN future_from TEXT")
            log.info("Migration: added monitored_series.future_from")

        vi_cols = {r["name"] for r in conn.execute("PRAGMA table_info(virtual_items)")}
        for col, typedef in [
            ("imdb_id", "TEXT"),
            ("quality", "TEXT"),
            ("source", "TEXT"),
            ("size_gb", "REAL"),
            ("season", "INTEGER"),
            ("episode", "INTEGER"),
            ("year", "INTEGER"),
            ("debrid_provider", "TEXT DEFAULT 'torbox'"),
            ("rd_id", "TEXT"),
            ("spore_tracks", "TEXT"),
            # Usenet support: "torrent" (default) or "usenet". When usenet,
            # the magnet slot holds the NZB download URL and torbox_id refers
            # to a usenet download row (different TorBox endpoint).
            ("protocol", "TEXT NOT NULL DEFAULT 'torrent'"),
            ("nzb_url", "TEXT"),
            ("usenet_id", "INTEGER"),
            ("identity_checked_at", "TEXT"),
            ("episode_file_proof", "TEXT"),
        ]:
            if col not in vi_cols:
                try:
                    conn.execute(f"ALTER TABLE virtual_items ADD COLUMN {col} {typedef}")
                    log.info("Migration: added virtual_items.%s", col)
                except Exception as _e:
                    log.warning("Migration: could not add virtual_items.%s: %s", col, _e)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_virtual_episode "
            "ON virtual_items(media_type, imdb_id, season, episode)"
        )

        enrichment_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(media_enrichment_queue)")
        }
        for col, typedef in [
            ("tmdb_id", "INTEGER"),
            ("year", "INTEGER"),
            ("next_attempt_at", "TEXT"),
            ("lease_id", "TEXT"),
            ("lease_expires_at", "TEXT"),
            ("plex_rating_key", "TEXT"),
            ("evidence_json", "TEXT"),
            ("quarantine_batch", "TEXT"),
            ("quarantine_previous_state", "TEXT"),
            ("quarantined_at", "TEXT"),
            ("dead_lettered_at", "TEXT"),
        ]:
            if col not in enrichment_cols:
                conn.execute(
                    f"ALTER TABLE media_enrichment_queue ADD COLUMN {col} {typedef}"
                )
                log.info("Migration: added media_enrichment_queue.%s", col)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_enrichment_ready "
            "ON media_enrichment_queue(state, next_attempt_at, priority, queued_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_enrichment_lease "
            "ON media_enrichment_queue(lease_expires_at)"
        )

        playback_cols = {r['name'] for r in conn.execute('PRAGMA table_info(plex_playback_events)')}
        for column, typedef in [('last_view_offset_ms', 'INTEGER'), ('last_progress_at', 'TEXT')]:
            if column not in playback_cols:
                conn.execute(f'ALTER TABLE plex_playback_events ADD COLUMN {column} {typedef}')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_plex_playback_progress ON plex_playback_events(last_progress_at DESC)')

        req_cols = {r["name"] for r in conn.execute("PRAGMA table_info(requests)")}
        if "tmdb_id" not in req_cols:
            conn.execute("ALTER TABLE requests ADD COLUMN tmdb_id INTEGER")
            log.info("Migration: added requests.tmdb_id")
            conn.execute("""
                UPDATE requests SET tmdb_id = (
                    SELECT COALESCE(w.tmdb_id, ms.tmdb_id, ur.tmdb_id)
                    FROM requests r2
                    LEFT JOIN watchlist w ON w.imdb_id = r2.imdb_id AND w.tmdb_id IS NOT NULL
                    LEFT JOIN monitored_series ms ON ms.imdb_id = r2.imdb_id AND ms.tmdb_id IS NOT NULL
                    LEFT JOIN user_requests ur ON ur.imdb_id = r2.imdb_id AND ur.tmdb_id IS NOT NULL
                    WHERE r2.id = requests.id
                    LIMIT 1
                ) WHERE tmdb_id IS NULL
            """)
            log.info("Migration: backfilled requests.tmdb_id from related tables")

        user_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "region" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN region TEXT NOT NULL DEFAULT 'NL'")
            log.info("Migration: added users.region")
        if "library_click_jellyfin" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN library_click_jellyfin INTEGER NOT NULL DEFAULT 0")
            log.info("Migration: added users.library_click_jellyfin")
        for col in ("discover_language_include", "discover_language_exclude"):
            if col not in user_cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                log.info("Migration: added users.%s", col)
        for col in ("mdblist_api_key", "mdblist_list_ids"):
            if col not in user_cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                log.info("Migration: added users.%s", col)

        # plugins/trakt owns trakt_watched (created by its own run_migrations(),
        # which runs after this function via plugin_loader.load_all()). An earlier
        # version of this migration also created a trakt_watched table with an
        # incompatible schema (extra tmdb_id NOT NULL/season/episode columns, no
        # UNIQUE(user_id, imdb_id)); since db.init() runs before plugin loading,
        # that wrong-shaped table would win the CREATE TABLE IF NOT EXISTS race and
        # the plugin's own inserts (ON CONFLICT(user_id, imdb_id)) would then fail.
        # Drop it here if it's still in that shape so the plugin can recreate it
        # correctly on next startup.
        _cols = {r["name"] for r in conn.execute("PRAGMA table_info(trakt_watched)")}
        if _cols and "season" in _cols:
            conn.execute("DROP TABLE trakt_watched")
            log.info("Migration: dropped trakt_watched (wrong schema from a removed "
                     "duplicate integration); plugins/trakt will recreate it correctly")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS favorite_actors (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                person_id   INTEGER NOT NULL,
                name        TEXT    NOT NULL,
                profile_path TEXT,
                added_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
                UNIQUE(user_id, person_id)
            )
        """)

        conn.commit()


def integrity_check() -> bool:
    """Run SQLite integrity_check. Logs warnings on failure, returns True if OK."""
    try:
        with _connect() as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            ok = bool(row) and (row[0] == "ok" or row["integrity_check"] == "ok")
        if ok:
            log.info("DB integrity: ok")
        else:
            log.error("DB integrity: %s", row)
        return ok
    except Exception as exc:
        log.error("DB integrity check failed: %s", exc)
        return False


def vacuum() -> None:
    try:
        with _connect() as conn:
            conn.execute("VACUUM")
        log.info("DB vacuum: done")
    except Exception as exc:
        log.warning("DB vacuum failed: %s", exc)


_PRUNE_TARGETS: dict[str, str] = {
    # table_name : timestamp_column. Whitelist so the table name never comes from input.
    "activity_log":     "created_at",
    "webhook_events":   "received_at",
    "metric_events":    "created_at",
    "playability_state": "updated_at",
    "search_runs":       "started_at",
    "release_candidates": "last_seen",
    "identity_repairs":  "created_at",
    "provider_cache_status": "expires_at",
    "plex_playback_events": "last_seen_at",
}


def prune_old(days: int = 90) -> dict[str, int]:
    """Delete rows in volatile tables older than N days. Returns count per table.
    Table names come from a hardcoded whitelist; only the day count is parameterized."""
    if not isinstance(days, int) or days < 0:
        raise ValueError("days must be a non-negative int")
    out: dict[str, int] = {}
    cutoff_modifier = f"-{days} days"
    with _connect() as conn:
        for tbl, ts_col in _PRUNE_TARGETS.items():
            try:
                cur = conn.execute(
                    f"DELETE FROM {tbl} WHERE {ts_col} < datetime('now', ?)",
                    (cutoff_modifier,),
                )
                out[tbl] = cur.rowcount or 0
            except Exception as exc:
                log.debug("prune %s failed: %s", tbl, exc)
                out[tbl] = 0
        # Keep per-run selection evidence only while its originating run exists.
        cur = conn.execute("DELETE FROM episode_selection_outcomes WHERE run_id NOT IN (SELECT id FROM search_runs)")
        out['episode_selection_outcomes'] = cur.rowcount or 0
        conn.commit()
    total = sum(out.values())
    if total:
        log.info("Pruned %d old row(s): %s", total, out)
    return out


# ── requests ──────────────────────────────────────────────────────────────────

def insert_request(title: str, imdb_id: str, media_type: str, seasons: list[int] | None = None,
                    tmdb_id: int | None = None) -> int:
    seasons_str = ",".join(str(s) for s in (seasons or []))
    with _connect() as conn:
        # cursor.lastrowid is unreliable here: on the ON CONFLICT/UPDATE path
        # (i.e. every retry of an existing imdb_id) SQLite does NOT update
        # last_insert_rowid(), so it can return a stale id left over from some
        # unrelated row's last real INSERT on this connection. Look the row up
        # explicitly instead of trusting lastrowid.
        conn.execute(
            "INSERT INTO requests (title, imdb_id, media_type, seasons, tmdb_id) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(imdb_id) DO UPDATE SET "
            "title=excluded.title, seasons=COALESCE(excluded.seasons, seasons), "
            "tmdb_id=COALESCE(excluded.tmdb_id, tmdb_id), "
            "updated_at=strftime('%Y-%m-%d %H:%M:%S', 'now')",
            (title, imdb_id, media_type, seasons_str or None, tmdb_id),
        )
        row = conn.execute("SELECT id FROM requests WHERE imdb_id=?", (imdb_id,)).fetchone()
        conn.commit()
        return row["id"]


def update_request(row_id: int, status: str, quality: str | None = None,
                   source: str | None = None, info_hash: str | None = None,
                   error: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE requests SET status=?, quality=?, source=?, info_hash=?, error=?,
               updated_at=strftime('%Y-%m-%d %H:%M:%S','now') WHERE id=?""",
            (status, quality, source, info_hash, error, row_id),
        )
        conn.commit()


def get_request_by_imdb(imdb_id: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM requests WHERE imdb_id=? ORDER BY created_at DESC LIMIT 1",
            (imdb_id,)
        ).fetchone()
        return dict(row) if row else None


def get_recent(limit: int = 100) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM requests ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def reconcile_wanted_movies() -> int:
    """Mark wanted movies as success if they already have a virtual_item (strm)."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE requests SET status='success' "
            "WHERE status='wanted' AND media_type='movie' "
            "AND EXISTS (SELECT 1 FROM virtual_items v "
            "WHERE v.imdb_id=requests.imdb_id AND v.media_type='movie')"
        )
        conn.commit()
        return cur.rowcount


def reconcile_wanted_episodes() -> int:
    """Mark wanted episodes as found if a matching virtual item exists.

    Episode identity is stored in dedicated virtual_items columns. Using those
    columns avoids reparsing every .strm path in Python on each scheduler run.
    """
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE wanted_episodes AS w SET status='found'
               WHERE w.status='wanted' AND EXISTS (
                 SELECT 1 FROM virtual_items AS v
                 WHERE v.media_type='series'
                   AND v.imdb_id=w.imdb_id
                   AND v.season=w.season
                   AND v.episode=w.episode
               ) AND NOT EXISTS (
                 SELECT 1 FROM playability_state AS ps
                 WHERE ps.content_key=(
                   w.imdb_id || ':S' || printf('%02d', w.season) ||
                   'E' || printf('%02d', w.episode)
                 )
                   AND ps.status='degraded'
                   AND ps.last_fail_reason='NO_FILE'
               )"""
        )
        conn.commit()
        return cur.rowcount


# ── monitored_series ──────────────────────────────────────────────────────────

def upsert_monitored_series(imdb_id: str, tmdb_id: int | None, title: str,
                            seasons: list[int], monitor_mode: str = "all",
                            added_at_date: str | None = None, merge=None) -> dict | None:
    """Store a show's monitoring row.

    One row serves every requester of a show. A caller that must not lose what another request
    stored passes merge(existing_row, monitor_mode, seasons, added_at_date), which returns the
    mode, seasons, start date and future_from to write. The read, the decision and the write then share one
    write transaction, so two requests arriving together each see the other's result, and the
    stored row is returned."""
    if merge is None:
        _write_monitored_series(_thread_conn(), imdb_id, tmdb_id, title, seasons, monitor_mode, added_at_date)
        return None
    conn = _thread_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM monitored_series WHERE imdb_id=?", (imdb_id,)).fetchone()
        monitor_mode, seasons, added_at_date, future_from = merge(
            dict(row) if row else None, monitor_mode, seasons, added_at_date)
        _write_monitored_series(conn, imdb_id, tmdb_id, title, seasons, monitor_mode, added_at_date, commit=False)
        # Only a merged write decides this column; a plain write leaves it as it was.
        conn.execute("UPDATE monitored_series SET future_from=? WHERE imdb_id=?", (future_from, imdb_id))
        stored = dict(conn.execute("SELECT * FROM monitored_series WHERE imdb_id=?", (imdb_id,)).fetchone())
        conn.execute("COMMIT")
        return stored
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _write_monitored_series(conn, imdb_id, tmdb_id, title, seasons, monitor_mode, added_at_date, commit=True):
    seasons_str = ",".join(str(s) for s in seasons)
    conn.execute(
        """INSERT INTO monitored_series (imdb_id, tmdb_id, title, seasons, monitor_mode, added_at_date)
           VALUES (?, ?, ?, ?, ?, COALESCE(?, strftime('%Y-%m-%d','now')))
           ON CONFLICT(imdb_id) DO UPDATE SET
             tmdb_id=COALESCE(excluded.tmdb_id, tmdb_id),
             title=excluded.title,
             seasons=excluded.seasons,
             monitor_mode=excluded.monitor_mode,
             added_at_date=CASE WHEN excluded.monitor_mode='future' AND ? IS NOT NULL
               THEN excluded.added_at_date ELSE monitored_series.added_at_date END,
             status='active'""",
        (imdb_id, tmdb_id, title, seasons_str, monitor_mode, added_at_date, added_at_date),
    )
    if commit:
        conn.commit()


def get_monitored_series_by_imdb(imdb_id: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM monitored_series WHERE imdb_id=?", (imdb_id,)).fetchone()
        return dict(row) if row else None


def get_monitored_series(status: str = "active", limit: int | None = None) -> list[dict]:
    with _connect() as conn:
        sql = ("SELECT * FROM monitored_series WHERE status=? "
               "ORDER BY COALESCE(last_checked, '') ASC, title")
        params: list = [status]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def get_all_monitored_series() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM monitored_series ORDER BY title").fetchall()
        return [dict(r) for r in rows]


def update_monitored_series(series_id: int, tmdb_id: int | None = None,
                             seasons: list[int] | None = None) -> None:
    with _connect() as conn:
        if tmdb_id is not None:
            conn.execute("UPDATE monitored_series SET tmdb_id=? WHERE id=?", (tmdb_id, series_id))
        if seasons is not None:
            conn.execute("UPDATE monitored_series SET seasons=? WHERE id=?",
                         (",".join(str(s) for s in seasons), series_id))
        conn.execute("UPDATE monitored_series SET last_checked=strftime('%Y-%m-%d %H:%M:%S','now') WHERE id=?",
                     (series_id,))
        conn.commit()


# ── wanted_episodes ───────────────────────────────────────────────────────────

def upsert_wanted_episode(imdb_id: str, tmdb_id: int | None, title: str,
                           season: int, episode: int, air_date: str | None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO wanted_episodes (imdb_id, tmdb_id, title, season, episode, air_date)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(imdb_id, season, episode) DO UPDATE SET
                 air_date=COALESCE(excluded.air_date, air_date),
                 status=CASE
                   WHEN status='found' THEN 'found'
                   WHEN status='metadata_removed' THEN 'wanted'
                   ELSE status
                 END""",
            (imdb_id, tmdb_id, title, season, episode, air_date),
        )
        conn.commit()


def mark_metadata_removed_episodes(imdb_id: str, season: int,
                                   valid_episodes: list[int]) -> int:
    """Stop retrying episode rows no longer present in current TMDB metadata.

    Virtual items and files are deliberately left untouched for review. The
    library repair path can quarantine them after confirming the metadata
    change, while the monitor no longer resurrects or retries the stale rows.
    """
    valid = sorted({int(ep) for ep in valid_episodes if int(ep) > 0})
    if not valid:
        return 0
    placeholders = ",".join("?" for _ in valid)
    with _connect() as conn:
        cur = conn.execute(
            f"""UPDATE wanted_episodes
                SET status='metadata_removed'
                WHERE imdb_id=? AND season=?
                  AND episode NOT IN ({placeholders})
                  AND status<>'metadata_removed'""",
            (imdb_id, int(season), *valid),
        )
        conn.commit()
        return cur.rowcount


def get_wanted_episodes(max_attempts: int = 10, limit: int | None = None,
                        recent_days: int = 90,
                        recent_fraction: float = 0.8) -> list[dict]:
    """Return episode searches that are due, reserving capacity for old misses.

    Retry cadence is 2h after attempt 1, 6h after attempt 2, 12h after attempt
    3, and daily thereafter. With a bounded batch, 80 percent is reserved for
    episodes aired in the last 90 days and the remainder drains older backlog.
    """
    due = """status='wanted' AND attempt_count < ?
             AND (air_date IS NULL OR air_date <= date('now'))
             AND (
               attempt_count=0 OR last_attempted IS NULL OR
               (attempt_count=1 AND last_attempted <= datetime('now','-2 hours')) OR
               (attempt_count=2 AND last_attempted <= datetime('now','-6 hours')) OR
               (attempt_count=3 AND last_attempted <= datetime('now','-12 hours')) OR
               (attempt_count>=4 AND last_attempted <= datetime('now','-24 hours'))
             )"""
    order = "ORDER BY attempt_count ASC, COALESCE(air_date, '') DESC"
    with _connect() as conn:
        if limit is None:
            rows = conn.execute(
                f"SELECT * FROM wanted_episodes WHERE {due} "
                f"ORDER BY CASE WHEN air_date >= date('now', ?) THEN 0 ELSE 1 END, "
                "attempt_count ASC, COALESCE(air_date, '') DESC",
                (max_attempts, f"-{max(1, recent_days)} days"),
            ).fetchall()
            return [dict(r) for r in rows]

        limit = max(1, int(limit))
        recent_cap = min(limit, max(1, round(limit * recent_fraction)))
        old_cap = limit - recent_cap
        cutoff = f"-{max(1, recent_days)} days"
        recent = conn.execute(
            f"SELECT * FROM wanted_episodes WHERE {due} "
            "AND air_date >= date('now', ?) " + order + " LIMIT ?",
            (max_attempts, cutoff, recent_cap),
        ).fetchall()
        old = conn.execute(
            f"SELECT * FROM wanted_episodes WHERE {due} "
            "AND (air_date IS NULL OR air_date < date('now', ?)) " + order + " LIMIT ?",
            (max_attempts, cutoff, old_cap),
        ).fetchall() if old_cap else []

        rows = list(recent) + list(old)
        remaining = limit - len(rows)
        if remaining:
            ids = [r["id"] for r in rows]
            exclusion = ""
            params: list = [max_attempts]
            if ids:
                exclusion = f" AND id NOT IN ({','.join('?' for _ in ids)})"
                params.extend(ids)
            params.append(remaining)
            rows.extend(conn.execute(
                f"SELECT * FROM wanted_episodes WHERE {due}{exclusion} " + order + " LIMIT ?",
                params,
            ).fetchall())
        return [dict(r) for r in rows]


def get_series_folder_imdb_map() -> dict[str, str]:
    """Map series folder names to imdb_id via virtual_items strm_path."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT imdb_id, strm_path FROM virtual_items "
            "WHERE media_type='series' AND imdb_id IS NOT NULL AND strm_path IS NOT NULL"
        ).fetchall()
    folder_map: dict[str, str] = {}
    for r in rows:
        parts = r["strm_path"].replace("\\", "/").split("/")
        for i, p in enumerate(parts):
            if p == "series" and i + 1 < len(parts):
                folder_map[parts[i + 1].lower()] = r["imdb_id"]
                break
    return folder_map


def get_all_wanted_episodes() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM wanted_episodes ORDER BY title, season, episode"
        ).fetchall()
        return [dict(r) for r in rows]


def get_wanted_episodes_with_search() -> list[dict]:
    """Wanted rows enriched with retry timing and the latest search summary."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT w.*,
                      CASE
                        WHEN w.status!='wanted' THEN NULL
                        WHEN w.attempt_count=0 OR w.last_attempted IS NULL THEN datetime('now')
                        WHEN w.air_date >= date('now','-3 days') AND w.attempt_count BETWEEN 1 AND 3
                          THEN datetime(w.last_attempted,'+30 minutes')
                        WHEN w.air_date >= date('now','-3 days') AND w.attempt_count BETWEEN 4 AND 8
                          THEN datetime(w.last_attempted,'+2 hours')
                        WHEN w.air_date >= date('now','-3 days')
                          THEN datetime(w.last_attempted,'+6 hours')
                        WHEN w.attempt_count=1 THEN datetime(w.last_attempted,'+2 hours')
                        WHEN w.attempt_count=2 THEN datetime(w.last_attempted,'+6 hours')
                        WHEN w.attempt_count=3 THEN datetime(w.last_attempted,'+12 hours')
                        ELSE datetime(w.last_attempted,'+24 hours')
                      END AS next_retry_at,
                      sr.status AS last_search_status,
                      sr.sources_json AS last_search_sources,
                      sr.counts_json AS last_search_counts,
                      sr.chosen_source AS chosen_source,
                      sr.error AS last_search_error,
                      sr.started_at AS last_search_at
               FROM wanted_episodes w
               LEFT JOIN search_runs sr ON sr.id=(
                 SELECT id FROM search_runs
                 WHERE content_key=(w.imdb_id || ':S' || printf('%02d', w.season) ||
                                    'E' || printf('%02d', w.episode))
                 ORDER BY id DESC LIMIT 1
               )
               ORDER BY w.title, w.season, w.episode"""
        ).fetchall()
    import json
    result = []
    for raw in rows:
        row = dict(raw)
        for field in ("last_search_sources", "last_search_counts"):
            value = row.get(field)
            try:
                row[field] = json.loads(value) if value else {}
            except ValueError:
                row[field] = {}
        result.append(row)
    return result


def get_fresh_wanted_episodes(limit: int = 12,
                              window_days: int = 3) -> list[dict]:
    """Return newly aired episodes due for the fast release-window lane.

    Undated rows stay in the regular lane. They are mostly back-catalog that
    TMDB never dated, and they used to take about 95 percent of this lane,
    so a new episode that missed a few early searches sat behind thousands
    of them until its window closed.
    """
    cutoff = f"-{max(1, int(window_days))} days"
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM wanted_episodes
               WHERE status='wanted'
                 AND air_date IS NOT NULL
                 AND air_date <= date('now')
                 AND air_date >= date('now', ?)
                 AND (
                   attempt_count=0 OR last_attempted IS NULL OR
                   (attempt_count BETWEEN 1 AND 3 AND
                    last_attempted <= datetime('now','-30 minutes')) OR
                   (attempt_count BETWEEN 4 AND 8 AND
                    last_attempted <= datetime('now','-2 hours')) OR
                   (attempt_count>=9 AND
                    last_attempted <= datetime('now','-6 hours'))
                 )
               ORDER BY CASE WHEN air_date=date('now') THEN 0 ELSE 1 END,
                        attempt_count ASC, air_date DESC
               LIMIT ?""",
            (cutoff, max(1, int(limit))),
        ).fetchall()
    return [dict(r) for r in rows]


def promote_aired_episodes(today: str) -> int:
    """Mark not_aired rows as wanted once their air date has arrived.

    Before this, only the per-show metadata refresh did it, and that reaches
    each show about once a week. An aired episode could wait days before its
    first search and miss the fresh-release window entirely.
    """
    with _connect() as conn:
        cursor = conn.execute(
            """UPDATE wanted_episodes SET status='wanted'
               WHERE status='not_aired'
                 AND air_date IS NOT NULL
                 AND air_date <= ?""",
            (today,),
        )
        conn.commit()
    return cursor.rowcount


def mark_episode_status(imdb_id: str, season: int, episode: int, status: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE wanted_episodes SET status=? WHERE imdb_id=? AND season=? AND episode=?",
            (status, imdb_id, season, episode),
        )
        conn.commit()


def requeue_wanted_episode(imdb_id: str, season: int, episode: int) -> bool:
    """Make a previously found episode immediately eligible for another search."""
    with _connect() as conn:
        cursor = conn.execute(
            """UPDATE wanted_episodes
               SET status='wanted', attempt_count=0, last_attempted=NULL
               WHERE imdb_id=? AND season=? AND episode=? AND status='found'""",
            (imdb_id, season, episode),
        )
        conn.commit()
    return cursor.rowcount > 0


def get_wanted_episode(imdb_id: str, season: int, episode: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM wanted_episodes
               WHERE imdb_id=? AND season=? AND episode=? LIMIT 1""",
            (imdb_id, season, episode),
        ).fetchone()
    return dict(row) if row else None


def increment_episode_attempt(episode_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE wanted_episodes SET
               attempt_count = attempt_count + 1,
               last_attempted = strftime('%Y-%m-%d %H:%M:%S','now'),
               first_attempted = COALESCE(first_attempted, strftime('%Y-%m-%d %H:%M:%S','now'))
               WHERE id=?""",
            (episode_id,),
        )
        conn.commit()


# ── media_items ───────────────────────────────────────────────────────────────

def upsert_media_item(imdb_id: str, title: str, media_type: str,
                       seerr_request_id: int | None = None,
                       requested_by: str | None = None,
                       requested_at: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO media_items (imdb_id, title, media_type, seerr_request_id,
                                        requested_by, requested_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(imdb_id, media_type) DO UPDATE SET
                 title=excluded.title,
                 seerr_request_id=COALESCE(excluded.seerr_request_id, seerr_request_id),
                 requested_by=COALESCE(excluded.requested_by, requested_by),
                 requested_at=COALESCE(excluded.requested_at, requested_at)""",
            (imdb_id, title, media_type, seerr_request_id, requested_by, requested_at),
        )
        conn.commit()


def update_media_item_status(imdb_id: str, media_type: str,
                              status: str, strm_found: bool = False) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE media_items SET status=?, strm_found=?,
               last_checked=strftime('%Y-%m-%d %H:%M:%S','now')
               WHERE imdb_id=? AND media_type=?""",
            (status, int(strm_found), imdb_id, media_type),
        )
        conn.commit()


def get_media_items(media_type: str | None = None) -> list[dict]:
    with _connect() as conn:
        if media_type:
            rows = conn.execute(
                "SELECT * FROM media_items WHERE media_type=? ORDER BY requested_at DESC",
                (media_type,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM media_items ORDER BY requested_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def get_unknown_media_items() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM media_items WHERE imdb_id LIKE 'unknown_%'"
        ).fetchall()
        return [dict(r) for r in rows]


def rekey_media_item(old_id: str, new_id: str, media_type: str) -> bool:
    with _connect() as conn:
        try:
            cur = conn.execute(
                "UPDATE media_items SET imdb_id=? WHERE imdb_id=? AND media_type=?",
                (new_id, old_id, media_type),
            )
            conn.commit()
            return cur.rowcount > 0
        except sqlite3.IntegrityError:
            conn.rollback()
            # new_id already exists (UNIQUE conflict)  -  the unknown_ row is a duplicate;
            # just delete it so the canonical entry remains. Only a real
            # UNIQUE-constraint violation means this - any other exception
            # (disk I/O, lock timeout) must not be treated the same way, or
            # a transient error would silently delete data instead of
            # surfacing the real problem.
            try:
                conn.execute(
                    "DELETE FROM media_items WHERE imdb_id=? AND media_type=?",
                    (old_id, media_type),
                )
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                return False


# ── cleanup_runs ──────────────────────────────────────────────────────────────

def insert_cleanup_run() -> int:
    with _connect() as conn:
        cur = conn.execute("INSERT INTO cleanup_runs DEFAULT VALUES")
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]


def update_cleanup_run(run_id: int, scanned: int, repaired: int,
                        deleted: int, unfixable: int) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE cleanup_runs SET scanned=?, repaired=?, deleted=?, unfixable=? WHERE id=?",
            (scanned, repaired, deleted, unfixable, run_id),
        )
        conn.commit()


def get_last_cleanup_run() -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM cleanup_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


# ── repair_items ──────────────────────────────────────────────────────────────

def insert_repair_item(run_id: int, path: str, title: str | None, media_type: str | None,
                        old_torrent_id: str | None, new_info_hash: str | None,
                        status: str, reason: str | None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO repair_items
               (cleanup_run_id, path, title, media_type, old_torrent_id, new_info_hash, status, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, path, title, media_type, old_torrent_id, new_info_hash, status, reason),
        )
        conn.commit()


# ── activity_log ──────────────────────────────────────────────────────────────

def log_activity(event: str, title: str | None = None, message: str | None = None,
                  success: bool = True) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO activity_log (event, title, message, success) VALUES (?, ?, ?, ?)",
            (event, title, message, int(success)),
        )
        conn.commit()


def get_activity(limit: int = 100) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


# ── poster_cache ──────────────────────────────────────────────────────────────

def get_poster(imdb_id: str) -> str | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT poster_path FROM poster_cache WHERE imdb_id=?", (imdb_id,)
        ).fetchone()
        return row["poster_path"] if row else None


def set_poster(imdb_id: str, poster_path: str | None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO poster_cache (imdb_id, poster_path) VALUES (?, ?)
               ON CONFLICT(imdb_id) DO UPDATE SET poster_path=excluded.poster_path,
                  cached_at=strftime('%Y-%m-%d %H:%M:%S','now')""",
            (imdb_id, poster_path),
        )
        conn.commit()


def get_posters_batch(imdb_ids: list[str]) -> dict[str, str | None]:
    """Return poster_path for each imdb_id from the poster_cache, as a dict."""
    if not imdb_ids:
        return {}
    ph = ",".join("?" * len(imdb_ids))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT imdb_id, poster_path FROM poster_cache WHERE imdb_id IN ({ph})",
            imdb_ids,
        ).fetchall()
    return {r["imdb_id"]: r["poster_path"] for r in rows}


# ── virtual_items (Catbox mode) ───────────────────────────────────────────────

def insert_virtual_item(token: str, info_hash: str, magnet: str, title: str,
                         media_type: str, strm_path: str | None = None,
                         torbox_id: int | None = None, file_id: int | None = None,
                         imdb_id: str | None = None, quality: str | None = None,
                         source: str | None = None, size_gb: float | None = None,
                         season: int | None = None, episode: int | None = None,
                         year: int | None = None, protocol: str = "torrent",
                         nzb_url: str | None = None,
                         usenet_id: int | None = None,
                         episode_file_proof: dict | None = None) -> int:
    """Insert a virtual item.

    For torrents (protocol='torrent'): `magnet` holds the magnet URI and
    `info_hash` is the bittorrent infohash. catbox.materialize re-adds via
    torbox.add_magnet on first playback.

    For usenet (protocol='usenet'): `magnet` holds the NZB download URL
    (also mirrored to nzb_url for clarity), and `info_hash` is the synthetic
    sha1 used as a dedup/lookup key. catbox.materialize re-adds via
    torbox.add_nzb. `usenet_id` is the TorBox usenet download row id, set
    once the download completes.
    """
    proof_json = None
    if episode_file_proof is not None:
        import episode_selection
        import json
        proof = episode_selection.validate_proof(episode_file_proof)
        if (proof['info_hash'] != info_hash.lower() or proof['imdb_id'] != imdb_id
                or proof['season'] != season or proof['episode'] != episode
                or media_type != 'series' or protocol != 'torrent'):
            raise ValueError('virtual item/episode file proof mismatch')
        proof_json = json.dumps(proof, sort_keys=True)
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO virtual_items
               (token, info_hash, magnet, title, media_type, strm_path, torbox_id, file_id,
                imdb_id, quality, source, size_gb, season, episode, year,
                protocol, nzb_url, usenet_id, episode_file_proof)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (token, info_hash, magnet, title, media_type, strm_path, torbox_id, file_id,
             imdb_id, quality, source, size_gb, season, episode, year,
             protocol, nzb_url, usenet_id, proof_json),
        )
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]


def _log_release_swap(row: dict, info_hash: str, cleared_files: list[str]) -> None:
    """One line per swap, the proof that the old release's metadata went with
    it. Row ID and counts only: no title, token or path."""
    log.info("Release swap: item=%d new_hash=%s cleared_files=%d cleared_tracks=%d",
             row["id"], "yes" if info_hash.lower() != row["info_hash"].lower() else "no",
             len(cleared_files), int(row["spore_tracks"] is not None))


def update_virtual_item_upgrade(token: str, info_hash: str, magnet: str,
                                 quality: str | None, source: str | None) -> None:
    """Swap in a better torrent for an existing virtual item (upgrade). Clears the
    cached torbox_id and file_id so next playback re-materializes with new hash."""
    import spore_metadata
    with spore_metadata.token_lock(token), _connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT * FROM virtual_items WHERE token=?', (token,)).fetchone()
            cleared = spore_metadata.invalidate(dict(row)) if row is not None else []
            conn.execute(
            """UPDATE virtual_items
               SET info_hash=?, magnet=?, quality=?, source=?,
                   torbox_id=NULL, file_id=NULL, spore_tracks=NULL
               WHERE token=?""",
            (info_hash, magnet, quality, source, token),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if row is not None:
        _log_release_swap(row, info_hash, cleared)


def repoint_virtual_item(token: str, old_hash: str, info_hash: str, magnet: str,
                         quality: str | None, source: str | None,
                         size_gb: float | None) -> bool:
    """Point an item at a different cached torrent, only if it still holds
    old_hash. Clears everything that belonged to the old release (TorBox ids,
    probed Spore tracks, usenet and RealDebrid state) so the next play and the
    stub probe start from the new one. Returns whether the row changed."""
    import spore_metadata
    with spore_metadata.token_lock(token), _connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT * FROM virtual_items WHERE token=? AND lower(info_hash)=lower(?)', (token, old_hash)).fetchone()
            if row is None:
                conn.rollback()
                return False
            cleared = spore_metadata.invalidate(dict(row))
            cur = conn.execute(
            """UPDATE virtual_items
               SET info_hash=?, magnet=?, quality=?, source=?, size_gb=?,
                   torbox_id=NULL, file_id=NULL, spore_tracks=NULL,
                   protocol='torrent', debrid_provider='torbox', rd_id=NULL,
                   nzb_url=NULL, usenet_id=NULL
               WHERE token=? AND lower(info_hash)=lower(?)""",
            (info_hash.lower(), magnet, quality, source, size_gb, token, old_hash),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if cur.rowcount == 1:
        _log_release_swap(row, info_hash, cleared)
    return cur.rowcount == 1


def get_upgradeable_virtual_items() -> list[dict]:
    """Return movie virtual items that have a stored quality below 2160p."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM virtual_items
               WHERE imdb_id IS NOT NULL AND media_type='movie'
               ORDER BY created_at DESC"""
        ).fetchall()
    ranks = {"2160p": 4, "1080p": 3, "720p": 2, "480p": 1}
    return [dict(r) for r in rows if ranks.get((r["quality"] or "?"), 0) < 4]


def get_virtual_item(token: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM virtual_items WHERE token=?", (token,)).fetchone()
        return dict(row) if row else None


def get_virtual_item_by_hash(info_hash: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM virtual_items WHERE info_hash=?", (info_hash.lower(),)
        ).fetchone()
        return dict(row) if row else None


def get_virtual_items_by_hash(info_hash: str) -> list[dict]:
    """Return ALL virtual_items with this info_hash (movies: 1, season packs: N episodes)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM virtual_items WHERE info_hash=?", (info_hash.lower(),)
        ).fetchall()
        return [dict(r) for r in rows]


def get_unprobed_spore_items(limit: int | None = None) -> list[dict]:
    """Return virtual_items that have a strm_path but no spore_tracks yet."""
    with _connect() as conn:
        sql = ("SELECT * FROM virtual_items WHERE strm_path IS NOT NULL "
               "AND spore_tracks IS NULL "
               "ORDER BY COALESCE(last_played, '') DESC, created_at DESC")
        params: list = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def get_all_virtual_items() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM virtual_items ORDER BY last_played DESC, created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def get_virtual_items_missing_identity(limit: int = 500) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM virtual_items
               WHERE imdb_id IS NULL OR imdb_id='' OR imdb_id NOT GLOB 'tt[0-9]*'
                  OR (media_type='series' AND (season IS NULL OR episode IS NULL))
               ORDER BY COALESCE(identity_checked_at, '') ASC,
                        CASE WHEN last_played IS NULL THEN 1 ELSE 0 END,
                        last_played DESC, created_at DESC
               LIMIT ?""",
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_identity_gap_counts() -> dict:
    with _connect() as conn:
        row = conn.execute(
            """SELECT
                 SUM(CASE WHEN imdb_id IS NULL OR imdb_id='' OR imdb_id NOT GLOB 'tt[0-9]*'
                          THEN 1 ELSE 0 END) AS missing_imdb,
                 SUM(CASE WHEN media_type='series' AND season IS NULL THEN 1 ELSE 0 END) AS missing_season,
                 SUM(CASE WHEN media_type='series' AND episode IS NULL THEN 1 ELSE 0 END) AS missing_episode
               FROM virtual_items"""
        ).fetchone()
    return {key: int(row[key] or 0) for key in row.keys()}


def get_virtual_item_spore_index() -> list[dict]:
    """Return only fields needed by the spore status sweep."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT token, info_hash, media_type, season, episode, file_id, "
            "imdb_id, protocol, debrid_provider, episode_file_proof "
            "FROM virtual_items"
        ).fetchall()
        return [dict(r) for r in rows]


def get_virtual_items_by_imdb(imdb_id: str, media_type: str | None = None) -> list[dict]:
    with _connect() as conn:
        if media_type:
            rows = conn.execute(
                "SELECT * FROM virtual_items WHERE imdb_id=? AND media_type=? ORDER BY created_at DESC",
                (imdb_id, media_type),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM virtual_items WHERE imdb_id=? ORDER BY created_at DESC",
                (imdb_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def get_series_strm_paths() -> list[tuple[str, str]]:
    """(imdb_id, strm_path) for every series virtual item that has both."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT imdb_id, strm_path FROM virtual_items
               WHERE media_type='series' AND imdb_id IS NOT NULL
                 AND strm_path IS NOT NULL"""
        ).fetchall()
    return [(r["imdb_id"], r["strm_path"]) for r in rows]


def get_movie_strm_paths() -> list[tuple[str, str]]:
    """Return movie IMDb IDs and paths for identity-safe folder cleanup."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT imdb_id, strm_path FROM virtual_items
               WHERE media_type='movie' AND imdb_id IS NOT NULL
                 AND strm_path IS NOT NULL"""
        ).fetchall()
    return [(r["imdb_id"], r["strm_path"]) for r in rows]


def get_virtual_item_by_episode(imdb_id: str, season: int, episode: int) -> dict | None:
    """Return the virtual_item for a specific series episode, or None if not registered."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM virtual_items WHERE imdb_id=? AND season=? AND episode=? LIMIT 1",
            (imdb_id, season, episode),
        ).fetchone()
        return dict(row) if row else None


def update_virtual_torbox_id(token: str, torbox_id: int | None) -> None:
    with _connect() as conn:
        conn.execute("UPDATE virtual_items SET torbox_id=? WHERE token=?", (torbox_id, token))
        conn.commit()


def update_virtual_file_id(token: str, file_id: int) -> None:
    import spore_metadata
    with spore_metadata.token_lock(token), _connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            row = conn.execute('SELECT * FROM virtual_items WHERE token=?', (token,)).fetchone()
            if row is not None and row['file_id'] != file_id:
                spore_metadata.invalidate(dict(row))
                conn.execute('UPDATE virtual_items SET file_id=?, spore_tracks=NULL WHERE token=?', (file_id, token))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def update_virtual_item_imdb(token: str, imdb_id: str) -> None:
    with _connect() as conn:
        conn.execute("UPDATE virtual_items SET imdb_id=? WHERE token=?", (imdb_id, token))
        conn.commit()


def update_virtual_item_identity(token: str, imdb_id: str | None,
                                 season: int | None,
                                 episode: int | None) -> None:
    """Persist a conservatively resolved identity for one virtual item."""
    with _connect() as conn:
        conn.execute(
            """UPDATE virtual_items
               SET imdb_id=COALESCE(?, imdb_id),
                   season=COALESCE(?, season),
                   episode=COALESCE(?, episode)
               WHERE token=?""",
            (imdb_id, season, episode, token),
        )
        conn.commit()


def touch_virtual_identity_check(token: str) -> None:
    """Advance the repair cursor even when no safe identity match was found."""
    with _connect() as conn:
        conn.execute(
            "UPDATE virtual_items SET identity_checked_at=datetime('now') WHERE token=?",
            (token,),
        )
        conn.commit()


def update_virtual_debrid_provider(token: str, provider: str) -> None:
    with _connect() as conn:
        conn.execute("UPDATE virtual_items SET debrid_provider=? WHERE token=?", (provider, token))
        conn.commit()


def update_virtual_rd_id(token: str, rd_id: str | None) -> None:
    with _connect() as conn:
        conn.execute("UPDATE virtual_items SET rd_id=? WHERE token=?", (rd_id, token))
        conn.commit()


def update_virtual_usenet_id(token: str, usenet_id: int | None) -> None:
    with _connect() as conn:
        conn.execute("UPDATE virtual_items SET usenet_id=? WHERE token=?",
                      (usenet_id, token))
        conn.commit()


def update_virtual_protocol(token: str, protocol: str,
                            nzb_url: str | None = None,
                            usenet_id: int | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE virtual_items SET protocol=?, nzb_url=?, usenet_id=?
               WHERE token=?""",
            (protocol, nzb_url, usenet_id, token),
        )
        conn.commit()


def _escape_like(s: str) -> str:
    """Escape SQLite LIKE metacharacters so a literal prefix match doesn't
    accidentally also match unrelated paths (e.g. a folder name containing
    an underscore, which LIKE treats as "any single character")."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def update_virtual_strm_path_prefix(old_prefix: str, new_prefix: str) -> int:
    """Update strm_path for all virtual_items whose path starts with old_prefix.

    Escapes LIKE metacharacters in the prefix (upstream's _escape_like fix) so a
    folder name containing '_' or '%' can't match unrelated paths."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT token, strm_path FROM virtual_items WHERE strm_path LIKE ? ESCAPE '\\'",
            (_escape_like(old_prefix) + "%",),
        ).fetchall()
        count = 0
        for row in rows:
            new_path = new_prefix + row["strm_path"][len(old_prefix):]
            conn.execute("UPDATE virtual_items SET strm_path=? WHERE token=?",
                         (new_path, row["token"]))
            count += 1
        conn.commit()
        return count


def update_virtual_item_strm_path(old_path: str, new_path: str) -> int:
    """Point virtual_items.strm_path at a new path after a single file move/rename
    (as opposed to rename_virtual_item_paths, which rewrites a whole directory
    prefix - anchored to a "/" boundary - and assumes filenames are unchanged)."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE virtual_items SET strm_path=? WHERE strm_path=?",
            (new_path, old_path),
        )
        conn.commit()
        return cur.rowcount


def update_virtual_item_strm_path_if_unset(token: str, new_path: str) -> int:
    """Bind a legacy Catbox row to its file only while strm_path is NULL."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE virtual_items SET strm_path=? WHERE token=? AND strm_path IS NULL",
            (new_path, token),
        )
        conn.commit()
        return cur.rowcount


def get_virtual_item_imdb_ids_under_path(directory: str) -> set[str]:
    """Return the distinct IMDb identities stored below one media directory."""
    prefix = directory.rstrip("/") + "/"
    with _connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT imdb_id FROM virtual_items "
            "WHERE strm_path LIKE ? ESCAPE '\\' AND imdb_id IS NOT NULL AND imdb_id != ''",
            (_escape_like(prefix) + "%",),
        ).fetchall()
    return {str(row["imdb_id"]) for row in rows}


def save_spore_tracks(token: str, tracks: dict) -> None:
    """Persist audio/subtitle track info from ffprobe so stub regeneration can reuse it."""
    import json as _json
    import spore_metadata
    spore_metadata.assert_current(token)
    with _connect() as conn:
        conn.execute(
            "UPDATE virtual_items SET spore_tracks=? WHERE token=?",
            (_json.dumps(tracks), token),
        )
        conn.commit()


def load_spore_tracks(token: str) -> dict | None:
    """Return stored probe track info, or None if not yet probed."""
    import json as _json
    with _connect() as conn:
        row = conn.execute(
            "SELECT spore_tracks FROM virtual_items WHERE token=?", (token,)
        ).fetchone()
    if row and row["spore_tracks"]:
        try:
            return _json.loads(row["spore_tracks"])
        except Exception:
            return None
    return None


def touch_virtual_item(token: str) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE virtual_items SET
               last_played=strftime('%Y-%m-%d %H:%M:%S','now'),
               play_count=play_count+1 WHERE token=?""",
            (token,),
        )
        conn.commit()


def queue_media_enrichment(items: list[dict], reason: str = "playback") -> int:
    """Idempotently queue media for release-specific analysis.

    Completed work remains valid while the token still resolves to the same
    info hash. A re-resolve changes the hash and queues the new release because
    its marker timestamps and preview frames may differ.
    """
    if not items:
        return 0
    changed = 0
    with _connect() as conn:
        for item in items:
            token = item.get("token")
            info_hash = item.get("info_hash")
            title = item.get("title")
            if not (token and info_hash and title):
                continue
            priority = int(item.get("enrichment_priority", 100))
            imdb_id = item.get("imdb_id")
            tmdb_id = item.get("tmdb_id") or get_tmdb_id_for_imdb(imdb_id, conn=conn)
            before = conn.total_changes
            conn.execute(
                """
                INSERT INTO media_enrichment_queue
                    (token, info_hash, imdb_id, tmdb_id, title, media_type,
                     season, episode, year, priority, reason, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued')
                ON CONFLICT(token) DO UPDATE SET
                    info_hash=excluded.info_hash,
                    imdb_id=COALESCE(excluded.imdb_id, media_enrichment_queue.imdb_id),
                    tmdb_id=COALESCE(excluded.tmdb_id, media_enrichment_queue.tmdb_id),
                    title=excluded.title,
                    media_type=excluded.media_type,
                    season=excluded.season,
                    episode=excluded.episode,
                    year=COALESCE(excluded.year, media_enrichment_queue.year),
                    priority=MIN(media_enrichment_queue.priority, excluded.priority),
                    reason=excluded.reason,
                    state=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                          OR (media_enrichment_queue.state='quarantined'
                              AND excluded.reason='plex-session')
                        THEN 'queued' ELSE media_enrichment_queue.state END,
                    attempts=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                          OR (media_enrichment_queue.state='quarantined'
                              AND excluded.reason='plex-session')
                        THEN 0 ELSE media_enrichment_queue.attempts END,
                    last_error=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                          OR (media_enrichment_queue.state='quarantined'
                              AND excluded.reason='plex-session')
                        THEN NULL ELSE media_enrichment_queue.last_error END,
                    completed_at=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                        THEN NULL ELSE media_enrichment_queue.completed_at END,
                    next_attempt_at=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                          OR (media_enrichment_queue.state='quarantined'
                              AND excluded.reason='plex-session')
                        THEN NULL ELSE media_enrichment_queue.next_attempt_at END,
                    lease_id=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                        THEN NULL ELSE media_enrichment_queue.lease_id END,
                    lease_expires_at=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                        THEN NULL ELSE media_enrichment_queue.lease_expires_at END,
                    plex_rating_key=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                        THEN NULL ELSE media_enrichment_queue.plex_rating_key END,
                    evidence_json=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                        THEN NULL ELSE media_enrichment_queue.evidence_json END,
                    dead_lettered_at=CASE
                        WHEN media_enrichment_queue.info_hash != excluded.info_hash
                          OR (media_enrichment_queue.state='quarantined'
                              AND excluded.reason='plex-session')
                        THEN NULL ELSE media_enrichment_queue.dead_lettered_at END,
                    quarantine_batch=CASE
                        WHEN media_enrichment_queue.state='quarantined'
                             AND excluded.reason='plex-session'
                        THEN NULL ELSE media_enrichment_queue.quarantine_batch END,
                    quarantine_previous_state=CASE
                        WHEN media_enrichment_queue.state='quarantined'
                             AND excluded.reason='plex-session'
                        THEN NULL ELSE media_enrichment_queue.quarantine_previous_state END,
                    quarantined_at=CASE
                        WHEN media_enrichment_queue.state='quarantined'
                             AND excluded.reason='plex-session'
                        THEN NULL ELSE media_enrichment_queue.quarantined_at END,
                    updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
                WHERE media_enrichment_queue.info_hash != excluded.info_hash
                   OR excluded.priority < media_enrichment_queue.priority
                   OR (media_enrichment_queue.imdb_id IS NULL
                       AND excluded.imdb_id IS NOT NULL)
                   OR (media_enrichment_queue.tmdb_id IS NULL
                       AND excluded.tmdb_id IS NOT NULL)
                   OR (media_enrichment_queue.year IS NULL
                       AND excluded.year IS NOT NULL)
                   OR (media_enrichment_queue.state='quarantined'
                       AND excluded.reason='plex-session')
                """,
                (token, info_hash, imdb_id, tmdb_id, title,
                 item.get("media_type") or "series", item.get("season"),
                 item.get("episode"), item.get("year"), priority, reason),
            )
            if conn.total_changes > before:
                changed += 1
        conn.commit()
    return changed


def get_tmdb_id_for_imdb(imdb_id: str | None, conn=None) -> int | None:
    """Return a TMDB identity only when durable sources agree on it."""
    if not imdb_id:
        return None
    if conn is None:
        conn = _thread_conn()
    rows = conn.execute(
        """
        SELECT DISTINCT tmdb_id FROM (
            SELECT tmdb_id FROM requests
             WHERE imdb_id=? AND tmdb_id IS NOT NULL
            UNION ALL
            SELECT tmdb_id FROM monitored_series
             WHERE imdb_id=? AND tmdb_id IS NOT NULL
            UNION ALL
            SELECT tmdb_id FROM wanted_episodes
             WHERE imdb_id=? AND tmdb_id IS NOT NULL
            UNION ALL
            SELECT tmdb_id FROM watchlist
             WHERE imdb_id=? AND tmdb_id IS NOT NULL
            UNION ALL
            SELECT tmdb_id FROM user_requests
             WHERE imdb_id=? AND tmdb_id IS NOT NULL
        ) ORDER BY tmdb_id
        """,
        (imdb_id, imdb_id, imdb_id, imdb_id, imdb_id),
    ).fetchall()
    return int(rows[0]["tmdb_id"]) if len(rows) == 1 else None


def _enrichment_eligible_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}state IN ('queued', 'staged', 'retry', 'failed') "
        f"AND {prefix}attempts < ? "
        f"AND ({prefix}next_attempt_at IS NULL "
        f"OR {prefix}next_attempt_at <= strftime('%Y-%m-%d %H:%M:%S','now')) "
        f"AND {prefix}lease_id IS NULL"
    )


def _release_expired_enrichment_claims(conn, max_attempts: int,
                                        retry_base_seconds: int,
                                        error: str,
                                        release_all: bool = False) -> int:
    rows = conn.execute(
        """
        SELECT token, attempts
          FROM media_enrichment_queue
         WHERE (
                 lease_id IS NOT NULL
                 AND state IN ('claimed', 'downloading', 'staged', 'analyzing')
                 AND (?=1 OR lease_expires_at IS NULL
                      OR lease_expires_at <= strftime('%Y-%m-%d %H:%M:%S','now'))
               )
            OR (
                 lease_id IS NULL
                 AND state IN ('claimed', 'downloading', 'analyzing')
               )
        """,
        (int(bool(release_all)),),
    ).fetchall()
    for row in rows:
        attempts = int(row["attempts"] or 0)
        if attempts >= max_attempts:
            state = "dead_letter"
            modifier = None
        else:
            state = "retry"
            delay = min(
                86400,
                retry_base_seconds * (2 ** max(0, attempts - 1)),
            )
            modifier = f"+{delay} seconds"
        conn.execute(
            """
            UPDATE media_enrichment_queue
               SET state=?, last_error=?,
                   next_attempt_at=CASE WHEN ? IS NULL
                       THEN NULL ELSE datetime('now', ?) END,
                   dead_lettered_at=CASE WHEN ?='dead_letter'
                       THEN strftime('%Y-%m-%d %H:%M:%S','now') ELSE NULL END,
                   lease_id=NULL, lease_expires_at=NULL,
                   updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
             WHERE token=?
            """,
            (state, error[:500], modifier, modifier, state, row["token"]),
        )
    return len(rows)


def _dead_letter_exhausted_or_orphaned(conn, max_attempts: int) -> int:
    exhausted = conn.execute(
        """
        UPDATE media_enrichment_queue
           SET state='dead_letter', next_attempt_at=NULL,
               last_error=COALESCE(last_error, 'maximum enrichment attempts reached'),
               dead_lettered_at=COALESCE(
                   dead_lettered_at, strftime('%Y-%m-%d %H:%M:%S','now')
               ),
               updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
         WHERE state IN ('queued', 'staged', 'retry', 'failed')
           AND attempts >= ? AND lease_id IS NULL
        """,
        (max_attempts,),
    ).rowcount
    orphaned = conn.execute(
        """
        UPDATE media_enrichment_queue
           SET state='dead_letter', next_attempt_at=NULL,
               last_error='virtual media item no longer exists',
               dead_lettered_at=COALESCE(
                   dead_lettered_at, strftime('%Y-%m-%d %H:%M:%S','now')
               ),
               updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
         WHERE state IN ('queued', 'staged', 'retry', 'failed')
           AND lease_id IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM virtual_items v
                WHERE v.token=media_enrichment_queue.token
           )
        """
    ).rowcount
    return exhausted + orphaned


def get_enrichment_batch() -> list[dict]:
    """Preview the next eligible batch without claiming it."""
    with _connect() as conn:
        first = conn.execute(
            f"SELECT * FROM media_enrichment_queue WHERE {_enrichment_eligible_sql()} "
            "ORDER BY CASE state WHEN 'staged' THEN 0 ELSE 1 END, "
            "priority, queued_at LIMIT 1",
            (5,),
        ).fetchone()
        if not first:
            return []
        if first["media_type"] == "series" and first["season"] is not None:
            selector = "q.imdb_id=?"
            selector_params: list = [first["imdb_id"]]
            if not first["imdb_id"]:
                base = (first["title"] or "").rsplit(" S", 1)[0]
                selector = "q.imdb_id IS NULL AND q.title LIKE ? ESCAPE '\\'"
                selector_params = [_escape_like(base) + " S%"]
            rows = conn.execute(
                f"""
                SELECT q.*, v.strm_path, v.file_id, v.torbox_id, v.protocol,
                       v.debrid_provider, v.size_gb, COALESCE(q.year, v.year) AS year
                FROM media_enrichment_queue q
                JOIN virtual_items v ON v.token=q.token
                WHERE {selector} AND q.season=?
                  AND {_enrichment_eligible_sql('q')}
                ORDER BY q.episode, q.priority
                """,
                (*selector_params, first["season"], 5),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT q.*, v.strm_path, v.file_id, v.torbox_id, v.protocol,
                       v.debrid_provider, v.size_gb, COALESCE(q.year, v.year) AS year
                FROM media_enrichment_queue q
                JOIN virtual_items v ON v.token=q.token
                WHERE q.token=?
                """,
                (first["token"],),
            ).fetchall()
        return [dict(r) for r in rows]


def claim_enrichment_batch(lease_id: str, lease_seconds: int = 28800,
                           max_attempts: int = 5,
                           retry_base_seconds: int = 900,
                           max_items: int = 14) -> list[dict]:
    """Atomically claim one eligible movie or series-season batch.

    Attempts increment in the same transaction as the lease. A failed batch is
    assigned a future retry time, so another title can progress immediately.
    """
    if not lease_id:
        raise ValueError("lease_id is required")
    lease_seconds = max(60, int(lease_seconds))
    max_attempts = min(_MAX_ENRICHMENT_ATTEMPTS, max(1, int(max_attempts)))
    retry_base_seconds = max(1, int(retry_base_seconds))
    max_items = max(1, int(max_items))
    conn = _thread_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _release_expired_enrichment_claims(
            conn, max_attempts, retry_base_seconds,
            "lease expired before completion",
        )
        _dead_letter_exhausted_or_orphaned(conn, max_attempts)
        first = conn.execute(
            f"SELECT * FROM media_enrichment_queue WHERE {_enrichment_eligible_sql()} "
            "ORDER BY CASE state WHEN 'staged' THEN 0 ELSE 1 END, "
            "priority, queued_at LIMIT 1",
            (max_attempts,),
        ).fetchone()
        if not first:
            conn.execute("COMMIT")
            return []

        params: list = []
        if first["media_type"] == "series" and first["season"] is not None:
            if first["imdb_id"]:
                group_sql = "imdb_id=? AND season=?"
                params.extend([first["imdb_id"], first["season"]])
            else:
                base = (first["title"] or "").rsplit(" S", 1)[0]
                group_sql = (
                    "imdb_id IS NULL AND title LIKE ? ESCAPE '\\' AND season=?"
                )
                params.extend([_escape_like(base) + " S%", first["season"]])
        else:
            group_sql = "token=?"
            params.append(first["token"])
        rows = conn.execute(
            f"SELECT token FROM media_enrichment_queue WHERE {group_sql} "
            f"AND {_enrichment_eligible_sql()} "
            "ORDER BY CASE state WHEN 'staged' THEN 0 ELSE 1 END, "
            "priority, episode, queued_at LIMIT ?",
            (*params, max_attempts, max_items),
        ).fetchall()
        tokens = [str(row["token"]) for row in rows]
        if not tokens:
            conn.execute("COMMIT")
            return []
        placeholders = ",".join("?" for _ in tokens)
        conn.execute(
            f"""
            UPDATE media_enrichment_queue
               SET state='claimed', attempts=attempts+1, lease_id=?,
                   lease_expires_at=datetime('now', ?),
                   started_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                   next_attempt_at=NULL,
                   updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
             WHERE token IN ({placeholders}) AND lease_id IS NULL
            """,
            (lease_id, f"+{lease_seconds} seconds", *tokens),
        )
        claimed = conn.execute(
            f"""
            SELECT q.*, v.strm_path, v.file_id, v.torbox_id, v.protocol,
                   v.debrid_provider, v.size_gb,
                   COALESCE(q.year, v.year) AS year
              FROM media_enrichment_queue q
              JOIN virtual_items v ON v.token=q.token
             WHERE q.token IN ({placeholders}) AND q.lease_id=?
             ORDER BY q.episode, q.priority
            """,
            (*tokens, lease_id),
        ).fetchall()
        conn.execute("COMMIT")
        return [dict(row) for row in claimed]
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def set_enrichment_claim_state(lease_id: str, tokens: list[str], state: str,
                               error: str | None = None) -> int:
    if not tokens:
        return 0
    placeholders = ",".join("?" for _ in tokens)
    fields = ["state=?", "updated_at=strftime('%Y-%m-%d %H:%M:%S','now')"]
    params: list = [state]
    if error is not None:
        fields.append("last_error=?")
        params.append(error[:500])
    params.extend(tokens)
    params.append(lease_id)
    with _connect() as conn:
        cursor = conn.execute(
            f"UPDATE media_enrichment_queue SET {', '.join(fields)} "
            f"WHERE token IN ({placeholders}) AND lease_id=? "
            "AND lease_expires_at > strftime('%Y-%m-%d %H:%M:%S','now')",
            params,
        )
        conn.commit()
        return cursor.rowcount


def renew_enrichment_claim(lease_id: str,
                           lease_seconds: int = 28800) -> int:
    """Extend every still-owned row in a live enrichment lease."""
    if not lease_id:
        return 0
    lease_seconds = max(60, int(lease_seconds))
    with _connect() as conn:
        cursor = conn.execute(
            """
            UPDATE media_enrichment_queue
               SET lease_expires_at=datetime('now', ?),
                   updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
             WHERE lease_id=?
               AND lease_expires_at > strftime('%Y-%m-%d %H:%M:%S','now')
               AND state IN ('claimed', 'downloading', 'staged', 'analyzing')
            """,
            (f"+{lease_seconds} seconds", lease_id),
        )
        conn.commit()
        return cursor.rowcount


def complete_enrichment_claim(lease_id: str, token: str, rating_key: str,
                              evidence: dict) -> bool:
    import json
    artifact = evidence.get("artifact") if isinstance(evidence, dict) else None
    if not (
        evidence.get("activity_completed") is True
        and evidence.get("metadata_changed") is True
        and evidence.get("stub_restored") is True
        and int(evidence.get("downloaded_bytes") or 0) > 0
        and isinstance(artifact, dict)
        and int(artifact.get("part_count") or 0) > 0
        and int(artifact.get("stream_count") or 0) > 0
    ):
        raise ValueError("positive Plex analysis completion evidence is required")
    with _connect() as conn:
        cursor = conn.execute(
            """
            UPDATE media_enrichment_queue
               SET state='complete', completed_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                   updated_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                   last_error=NULL, next_attempt_at=NULL,
                   lease_id=NULL, lease_expires_at=NULL,
                   plex_rating_key=?, evidence_json=?, dead_lettered_at=NULL
             WHERE token=? AND lease_id=?
               AND lease_expires_at > strftime('%Y-%m-%d %H:%M:%S','now')
            """,
            (str(rating_key), json.dumps(evidence, sort_keys=True), token, lease_id),
        )
        conn.commit()
        return cursor.rowcount == 1


def fail_enrichment_claim(lease_id: str, tokens: list[str], error: str,
                          max_attempts: int = 5,
                          retry_base_seconds: int = 900) -> dict[str, int]:
    """Release failed claimed items with bounded backoff or dead letter them."""
    result = {"retry": 0, "dead_letter": 0}
    if not tokens:
        return result
    max_attempts = min(_MAX_ENRICHMENT_ATTEMPTS, max(1, int(max_attempts)))
    retry_base_seconds = max(1, int(retry_base_seconds))
    conn = _thread_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in tokens)
        rows = conn.execute(
            f"SELECT token, attempts FROM media_enrichment_queue "
            f"WHERE token IN ({placeholders}) AND lease_id=?",
            (*tokens, lease_id),
        ).fetchall()
        for row in rows:
            attempts = int(row["attempts"])
            if attempts >= max_attempts:
                state = "dead_letter"
                modifier = None
                result[state] += 1
            else:
                state = "retry"
                delay = min(86400, retry_base_seconds * (2 ** max(0, attempts - 1)))
                modifier = f"+{delay} seconds"
                result[state] += 1
            conn.execute(
                """
                UPDATE media_enrichment_queue
                   SET state=?, last_error=?,
                       next_attempt_at=CASE WHEN ? IS NULL THEN NULL ELSE datetime('now', ?) END,
                       dead_lettered_at=CASE WHEN ?='dead_letter'
                           THEN strftime('%Y-%m-%d %H:%M:%S','now') ELSE NULL END,
                       lease_id=NULL, lease_expires_at=NULL,
                       updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
                 WHERE token=? AND lease_id=?
                """,
                (state, error[:500], modifier, modifier, state, row["token"], lease_id),
            )
        conn.execute("COMMIT")
        return result
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def defer_enrichment_claim(lease_id: str, tokens: list[str], reason: str,
                            staged_tokens: set[str] | None = None,
                            delay_seconds: int = 300) -> int:
    """Release work that lost an idle window without consuming a failure attempt."""
    staged_tokens = staged_tokens or set()
    changed = 0
    with _connect() as conn:
        for token in tokens:
            state = "staged" if token in staged_tokens else "queued"
            cursor = conn.execute(
                """
                UPDATE media_enrichment_queue
                   SET state=?, attempts=MAX(0, attempts-1), last_error=?,
                       next_attempt_at=datetime('now', ?),
                       lease_id=NULL, lease_expires_at=NULL,
                       updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
                 WHERE token=? AND lease_id=?
                """,
                (state, reason[:500], f"+{max(1, int(delay_seconds))} seconds",
                 token, lease_id),
            )
            changed += cursor.rowcount
        conn.commit()
    return changed


def get_enrichment_recovery_items() -> list[dict]:
    """Return only queue items that could own an interrupted stub overlay."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT q.token, q.state, v.strm_path
            FROM media_enrichment_queue q
            JOIN virtual_items v ON v.token=q.token
            WHERE q.state != 'complete'
            """
        ).fetchall()
        return [dict(row) for row in rows]


def reset_interrupted_enrichment(max_attempts: int = 5,
                                 retry_base_seconds: int = 900,
                                 release_all: bool = False) -> int:
    """Release abandoned in-flight claims with normal backoff.

    Callers may release unexpired claims only while holding the shared worker
    process lock, which proves the former owner is no longer running.
    """
    max_attempts = min(_MAX_ENRICHMENT_ATTEMPTS, max(1, int(max_attempts)))
    retry_base_seconds = max(1, int(retry_base_seconds))
    conn = _thread_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        changed = _release_expired_enrichment_claims(
            conn, max_attempts, retry_base_seconds,
            "resuming after interrupted worker",
            release_all=release_all,
        )
        conn.execute("COMMIT")
        return changed
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def get_enrichment_state(token: str) -> str | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT state FROM media_enrichment_queue WHERE token=?", (token,)
        ).fetchone()
        return str(row["state"]) if row else None


def set_enrichment_state(tokens: list[str], state: str,
                         error: str | None = None) -> None:
    if state == "complete":
        raise ValueError(
            "complete_enrichment_claim with positive evidence is required"
        )
    if not tokens:
        return
    placeholders = ",".join("?" for _ in tokens)
    with _connect() as conn:
        fields = ["state=?", "updated_at=strftime('%Y-%m-%d %H:%M:%S','now')"]
        params: list = [state]
        if state in ("downloading", "analyzing"):
            fields.extend([
                "started_at=COALESCE(started_at, strftime('%Y-%m-%d %H:%M:%S','now'))",
            ])
        if state == "complete":
            fields.extend([
                "completed_at=strftime('%Y-%m-%d %H:%M:%S','now')",
                "last_error=NULL",
            ])
        elif error is not None:
            fields.append("last_error=?")
            params.append(error[:500])
        params.extend(tokens)
        conn.execute(
            f"UPDATE media_enrichment_queue SET {', '.join(fields)} "
            f"WHERE token IN ({placeholders})",
            params,
        )
        conn.commit()


def get_series_enrichment_items(token: str, season_cap: int = 40,
                                next_count: int = 4) -> list[dict]:
    """Build the progression queue for a played episode."""
    item = get_virtual_item(token)
    if not item or item.get("media_type") != "series" or item.get("season") is None:
        return [item] if item else []
    imdb_id = item.get("imdb_id")
    with _connect() as conn:
        if imdb_id:
            rows = conn.execute(
                """SELECT * FROM virtual_items
                   WHERE media_type='series' AND imdb_id=? AND season IS NOT NULL
                   ORDER BY season, episode""",
                (imdb_id,),
            ).fetchall()
        else:
            base = (item.get("title") or "").rsplit(" S", 1)[0]
            rows = conn.execute(
                """SELECT * FROM virtual_items
                   WHERE media_type='series' AND title LIKE ? ESCAPE '\\'
                     AND season IS NOT NULL
                   ORDER BY season, episode""",
                (_escape_like(base) + " S%",),
            ).fetchall()
    current_season = int(item["season"])
    current_episode = int(item.get("episode") or 0)
    current_all = [dict(r) for r in rows if int(r["season"]) == current_season]
    current_all.sort(key=lambda row: int(row.get("episode") or 0))
    cap = max(1, min(int(season_cap), 12))
    current = [row for row in current_all if int(row.get("episode") or 0) >= current_episode]
    current = current[:cap]
    if len(current) < cap:
        selected = {row["token"] for row in current}
        preceding = [row for row in current_all if row["token"] not in selected]
        current = preceding[-(cap - len(current)):] + current
    later_seasons = sorted({int(r["season"]) for r in rows if int(r["season"]) > current_season})
    next_items: list[dict] = []
    if later_seasons:
        next_season = later_seasons[0]
        next_items = [dict(r) for r in rows if int(r["season"]) == next_season]
        next_items = next_items[:max(0, min(int(next_count), 2))]
    for row in current:
        ep = int(row.get("episode") or 0)
        if ep == current_episode + 1:
            row["enrichment_priority"] = 0
        elif ep == current_episode + 2:
            row["enrichment_priority"] = 1
        else:
            row["enrichment_priority"] = 10 + abs(ep - current_episode)
    for row in next_items:
        row["enrichment_priority"] = 100 + int(row.get("episode") or 0)
    return current + next_items


def enrichment_counts() -> dict[str, int]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT state, COUNT(*) AS n FROM media_enrichment_queue GROUP BY state"
        ).fetchall()
    return {r["state"]: r["n"] for r in rows}


def enrichment_metrics(max_attempts: int = 5) -> dict:
    max_attempts = min(_MAX_ENRICHMENT_ATTEMPTS, max(1, int(max_attempts)))
    with _connect() as conn:
        states = {
            str(row["state"]): int(row["n"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS n FROM media_enrichment_queue GROUP BY state"
            )
        }
        oldest = conn.execute(
            """
            SELECT CAST((julianday('now') - julianday(MIN(queued_at))) * 86400 AS INTEGER)
              FROM media_enrichment_queue
             WHERE state IN ('queued', 'staged', 'retry', 'failed')
               AND attempts < ?
               AND lease_id IS NULL
               AND (next_attempt_at IS NULL
                    OR next_attempt_at <= strftime('%Y-%m-%d %H:%M:%S','now'))
            """,
            (max_attempts,),
        ).fetchone()[0]
        last_success = conn.execute(
            """
            SELECT CAST((julianday('now') - julianday(MAX(completed_at))) * 86400 AS INTEGER)
              FROM media_enrichment_queue WHERE state='complete'
            """
        ).fetchone()[0]
        attempts = conn.execute(
            "SELECT COALESCE(SUM(attempts), 0) FROM media_enrichment_queue"
        ).fetchone()[0]
        playback_events = conn.execute(
            "SELECT COUNT(*) FROM plex_playback_events"
        ).fetchone()[0]
    return {
        "states": states,
        "oldest_ready_age_seconds": int(oldest) if oldest is not None else -1,
        "last_success_age_seconds": int(last_success) if last_success is not None else -1,
        "claim_attempts": int(attempts or 0),
        "playback_events": int(playback_events or 0),
    }


def find_virtual_item_by_plex_path(path: str) -> dict | None:
    """Resolve an exact Plex part path to one virtual item without title guessing."""
    normalized = str(path or "").replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    root_index = next(
        (idx for idx, part in enumerate(parts) if part in ("series", "movies")),
        None,
    )
    if root_index is None or root_index >= len(parts) - 1:
        return None
    relative = "/".join(parts[root_index:])
    if relative.lower().endswith(".mkv"):
        relative = relative[:-4] + ".strm"
    suffix = "/" + relative
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM virtual_items WHERE strm_path LIKE ? ESCAPE '\\'",
            ("%" + _escape_like(suffix),),
        ).fetchall()
    return dict(rows[0]) if len(rows) == 1 else None


def record_plex_playback_event(event_id: str, session_id: str, rating_key: str,
                               player_id: str | None,
                               token: str | None,
                               view_offset_ms: int | None = None) -> bool:
    """Record an authoritative Plex session and return true until it is queued."""
    conn = _thread_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        offset = view_offset_ms if type(view_offset_ms) is int and 0 <= view_offset_ms <= 2**63 - 1 else None
        row = conn.execute(
            "SELECT token, queued_at, last_view_offset_ms FROM plex_playback_events WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO plex_playback_events
                    (event_id, session_id, rating_key, player_id, token, last_view_offset_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_id, session_id, rating_key, player_id, token, offset),
            )
            needs_queue = bool(token)
        else:
            conn.execute(
                """
                UPDATE plex_playback_events
                   SET last_seen_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                       token=COALESCE(token, ?), player_id=COALESCE(player_id, ?),
                       last_progress_at=CASE
                           WHEN ? IS NOT NULL AND last_view_offset_ms IS NOT NULL
                                AND ? > last_view_offset_ms
                           THEN strftime('%Y-%m-%d %H:%M:%S','now')
                           ELSE last_progress_at END,
                       last_view_offset_ms=COALESCE(?, last_view_offset_ms)
                 WHERE event_id=?
                """,
                (token, player_id, offset, offset, offset, event_id),
            )
            needs_queue = bool(token) and row["queued_at"] is None
        conn.execute("COMMIT")
        return needs_queue
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise


def mark_plex_playback_event_queued(event_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            UPDATE plex_playback_events
               SET queued_at=COALESCE(queued_at, strftime('%Y-%m-%d %H:%M:%S','now')),
                   last_seen_at=strftime('%Y-%m-%d %H:%M:%S','now')
             WHERE event_id=?
            """,
            (event_id,),
        )
        conn.commit()


def recent_plex_playback(seconds: int = 600) -> bool:
    """Recent observed progress, not repeated failed session sightings.

    Live playing/paused/buffering remains independently protective. New or
    stalled sessions cannot renew this historical quiet period indefinitely.
    """
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT 1 FROM plex_playback_events
             WHERE last_progress_at > datetime('now', ?)
             LIMIT 1
            """,
            (f"-{max(1, int(seconds))} seconds",),
        ).fetchone()
    return row is not None


def quarantine_pending_enrichment(batch_id: str, reason: str) -> int:
    """Quarantine all unverified work while preserving completed evidence."""
    if not batch_id:
        raise ValueError("batch_id is required")
    with _connect() as conn:
        cursor = conn.execute(
            """
            UPDATE media_enrichment_queue
               SET quarantine_previous_state=state, state='quarantined',
                   quarantine_batch=?, quarantined_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                   last_error=?, lease_id=NULL, lease_expires_at=NULL,
                   updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
             WHERE state NOT IN ('complete', 'quarantined')
            """,
            (batch_id, reason[:500]),
        )
        conn.commit()
        return cursor.rowcount


def restore_quarantined_enrichment(batch_id: str) -> int:
    """Restore one quarantine batch without changing completed rows."""
    with _connect() as conn:
        cursor = conn.execute(
            """
            UPDATE media_enrichment_queue
               SET state=CASE
                       WHEN quarantine_previous_state IN ('claimed', 'downloading', 'analyzing')
                       THEN 'retry'
                       ELSE COALESCE(quarantine_previous_state, 'queued')
                   END,
                   quarantine_batch=NULL, quarantine_previous_state=NULL,
                   quarantined_at=NULL,
                   next_attempt_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                   updated_at=strftime('%Y-%m-%d %H:%M:%S','now')
             WHERE state='quarantined' AND quarantine_batch=?
            """,
            (batch_id,),
        )
        conn.commit()
        return cursor.rowcount


def get_quarantined_enrichment_tokens(batch_id: str) -> list[str]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT token FROM media_enrichment_queue
             WHERE state='quarantined' AND quarantine_batch=?
             ORDER BY token
            """,
            (batch_id,),
        ).fetchall()
    return [str(row["token"]) for row in rows]


def get_enrichment_tokens_by_state(state: str) -> list[str]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT token FROM media_enrichment_queue WHERE state=? ORDER BY token",
            (state,),
        ).fetchall()
    return [str(row["token"]) for row in rows]


def get_idle_virtual_items(cutoff_iso: str) -> list[dict]:
    """Items with a torbox_id and either last_played < cutoff or never played + created < cutoff.

    A TorBox torrent can serve several items (a season pack). As long as one of
    them is not idle, none of them is returned: releasing the torrent would take
    it away from the title that is in use."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM virtual_items
               WHERE torbox_id IS NOT NULL
                 AND COALESCE(last_played, created_at) < ?
                 AND torbox_id NOT IN (
                   SELECT torbox_id FROM virtual_items
                    WHERE torbox_id IS NOT NULL
                      AND COALESCE(last_played, created_at) >= ?
                 )""",
            (cutoff_iso, cutoff_iso),
        ).fetchall()
        return [dict(r) for r in rows]


def get_started_plex_items(cutoff: int) -> list[dict]:
    """Titles somebody opened in Plex since cutoff (epoch), one row per title
    and Plex item: token, rating_key, seen_at (epoch)."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT token, rating_key,
                      CAST(strftime('%s', MAX(last_seen_at)) AS INTEGER) AS seen_at
                 FROM plex_playback_events
                WHERE token IS NOT NULL AND last_seen_at >= datetime(?, 'unixepoch')
                GROUP BY token, rating_key""",
            (int(cutoff),),
        ).fetchall()
    return [dict(r) for r in rows]


def save_keep_ready_list(rows: list[tuple[str, str, str]]) -> None:
    """Replace the keep-ready list with (token, info_hash, reason) rows, all or
    nothing. What was tried or added stays known after a title leaves."""
    conn = _thread_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE keep_ready SET listed=0")
        conn.executemany(
            """INSERT INTO keep_ready (token, info_hash, reason) VALUES (?, ?, ?)
               ON CONFLICT(token) DO UPDATE SET
                   info_hash=excluded.info_hash, reason=excluded.reason, listed=1,
                   listed_at=strftime('%Y-%m-%d %H:%M:%S','now')""",
            rows,
        )
        conn.execute(
            """DELETE FROM keep_ready
                WHERE listed=0 AND torbox_id IS NULL
                  AND (last_add_at IS NULL OR last_add_at < datetime('now', '-7 days'))""")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def get_keep_ready_hashes(max_age_hours: int) -> set[str]:
    """Hashes on the keep-ready list, if it was renewed recently enough."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT info_hash FROM keep_ready WHERE listed=1 AND listed_at > datetime('now', ?)",
            (f"-{int(max_age_hours)} hours",),
        ).fetchall()
    return {r["info_hash"] for r in rows}


def get_keep_ready_rows(retry_hours: int) -> dict[str, dict]:
    """All keep-ready rows by token; `recent` tells whether the last add is
    younger than retry_hours."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT *, COALESCE(last_add_at > datetime('now', ?), 0) AS recent
                 FROM keep_ready""",
            (f"-{int(retry_hours)} hours",),
        ).fetchall()
    return {r["token"]: dict(r) for r in rows}


def set_keep_ready_state(token: str, state: str, attempt: bool = False,
                         clear_attempt: bool = False) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE keep_ready
                  SET state=?,
                      last_add_at=CASE WHEN ? THEN strftime('%Y-%m-%d %H:%M:%S','now')
                                       WHEN ? THEN NULL ELSE last_add_at END
                WHERE token=?""",
            (state, int(attempt), int(clear_attempt), token),
        )


def claim_keep_ready(token: str, info_hash: str, torbox_id: int,
                     stale_id: int | None) -> bool:
    """Give the item the torrent that was just added for it. False, and nothing
    changed, when the item moved to another release or torrent meanwhile."""
    conn = _thread_conn()
    conn.execute("BEGIN IMMEDIATE")
    try:
        changed = conn.execute(
            """UPDATE virtual_items SET torbox_id=?
                WHERE token=? AND lower(info_hash)=? AND torbox_id IS ?""",
            (torbox_id, token, info_hash.lower(), stale_id),
        ).rowcount
        if changed:
            conn.execute("UPDATE keep_ready SET state='added', torbox_id=? WHERE token=?",
                         (torbox_id, token))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return changed == 1


def torbox_id_in_use(torbox_id: int) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM virtual_items WHERE torbox_id=? LIMIT 1",
                            (torbox_id,)).fetchone() is not None


def sync_keep_ready_held(account_ids: set[int]) -> int:
    """Forget the added torrents that left the account; return how many are left.

    Counted against the account, not against virtual_items: a title that moved
    to another release no longer points to its old torrent, which still takes
    up room."""
    conn = _thread_conn()
    rows = conn.execute(
        "SELECT DISTINCT torbox_id FROM keep_ready WHERE torbox_id IS NOT NULL").fetchall()
    gone = [r["torbox_id"] for r in rows if r["torbox_id"] not in account_ids]
    conn.executemany("UPDATE keep_ready SET torbox_id=NULL WHERE torbox_id=?",
                     [(torbox_id,) for torbox_id in gone])
    return len(rows) - len(gone)


def delete_virtual_item(token: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM virtual_items WHERE token=?", (token,))
        conn.commit()


def restore_virtual_item(row: dict) -> None:
    """Re-insert a virtual_items row captured with get_virtual_item (undo a delete)."""
    with _connect() as conn:
        known = {r[1] for r in conn.execute("PRAGMA table_info(virtual_items)")}
        cols = [c for c in row if c in known]
        conn.execute(
            f"INSERT OR REPLACE INTO virtual_items ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in cols)})",
            [row[c] for c in cols])
        conn.commit()


def renumber_virtual_episode(token: str, episode: int, title: str, strm_path: str) -> None:
    """Move a series item to another episode number of the same season.

    Used when the same episode is renumbered, so a pinned file stays valid.
    """
    with _connect() as conn:
        conn.execute(
            "UPDATE virtual_items SET episode=?, title=?, strm_path=? WHERE token=?",
            (episode, title, strm_path, token))
        conn.commit()


def delete_virtual_item_by_strm_path(strm_path: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM virtual_items WHERE strm_path=?", (strm_path,))
        conn.commit()


def rename_virtual_item_paths(old_dir: str, new_dir: str) -> int:
    """Bulk-update strm_path in virtual_items when a folder is renamed.
    Replaces the old directory prefix with the new one. Returns rows updated."""
    old_prefix = old_dir.rstrip("/") + "/"
    new_prefix = new_dir.rstrip("/") + "/"
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE virtual_items
               SET strm_path = ? || SUBSTR(strm_path, ?)
               WHERE strm_path LIKE ? ESCAPE '\\'""",
            (new_prefix, len(old_prefix) + 1, _escape_like(old_prefix) + "%"),
        )
        conn.commit()
        return cur.rowcount


# ── failed_hashes (blacklist) ─────────────────────────────────────────────────

def record_failed_hash(info_hash: str, error: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO failed_hashes (info_hash, last_error) VALUES (?, ?)
               ON CONFLICT(info_hash) DO UPDATE SET
                 fail_count=fail_count+1,
                 last_error=COALESCE(excluded.last_error, last_error),
                 last_attempt=strftime('%Y-%m-%d %H:%M:%S','now')""",
            (info_hash, error),
        )
        conn.commit()


def get_failed_hash(info_hash: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM failed_hashes WHERE info_hash=?", (info_hash,)
        ).fetchone()
        return dict(row) if row else None


def get_blacklisted_hashes(threshold: int = 3) -> set[str]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT info_hash FROM failed_hashes WHERE fail_count >= ?", (threshold,)
        ).fetchall()
        return {r["info_hash"] for r in rows}


def get_all_failed_hashes() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM failed_hashes ORDER BY fail_count DESC, last_attempt DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def clear_failed_hash(info_hash: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM failed_hashes WHERE info_hash=?", (info_hash,))
        conn.commit()


# ── webhook idempotency ───────────────────────────────────────────────────────

def webhook_seen(dedup_key: str) -> bool:
    """Record a webhook event; return True if already seen (within DB).

    Only a UNIQUE-constraint violation on dedup_key means "already seen" -
    any other DB error (lock timeout, disk full, ...) must not be treated as
    a silent duplicate, or the webhook event would just vanish."""
    try:
        with _connect() as conn:
            conn.execute("INSERT INTO webhook_events (dedup_key) VALUES (?)", (dedup_key,))
            conn.commit()
            return False
    except sqlite3.IntegrityError:
        return True


def prune_webhook_events(max_age_hours: int = 24) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM webhook_events WHERE received_at < datetime('now', ?)",
            (f"-{int(max_age_hours)} hours",)
        )
        conn.commit()
        return cur.rowcount or 0


# ── retry queue ───────────────────────────────────────────────────────────────

def enqueue_retry(imdb_id: str, title: str, media_type: str, seasons: list[int] | None,
                   attempt: int, delay_seconds: int) -> None:
    if not isinstance(delay_seconds, int) or delay_seconds < 0:
        raise ValueError("delay_seconds must be a non-negative int")
    seasons_str = ",".join(str(s) for s in (seasons or []))
    delay_modifier = f"+{delay_seconds} seconds"
    with _connect() as conn:
        conn.execute(
            """INSERT INTO retry_queue (imdb_id, title, media_type, seasons, attempt, next_retry_at)
               VALUES (?, ?, ?, ?, ?, datetime('now', ?))""",
            (imdb_id, title, media_type, seasons_str or None, attempt, delay_modifier),
        )
        conn.commit()


def get_due_retries() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM retry_queue WHERE next_retry_at <= datetime('now') ORDER BY next_retry_at"
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_retries() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM retry_queue ORDER BY next_retry_at"
        ).fetchall()
        return [dict(r) for r in rows]


def remove_retry(retry_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM retry_queue WHERE id=?", (retry_id,))
        conn.commit()


# ── per-show quality override ─────────────────────────────────────────────────

def upsert_show_override(imdb_id: str, quality_preference: str | None,
                          allow_4k: bool | None, prefer_hevc: bool | None,
                          notes: str | None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO show_quality_override (imdb_id, quality_preference, allow_4k, prefer_hevc, notes)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(imdb_id) DO UPDATE SET
                 quality_preference=excluded.quality_preference,
                 allow_4k=excluded.allow_4k,
                 prefer_hevc=excluded.prefer_hevc,
                 notes=excluded.notes""",
            (imdb_id, quality_preference,
             None if allow_4k is None else int(allow_4k),
             None if prefer_hevc is None else int(prefer_hevc),
             notes),
        )
        conn.commit()


def get_show_override(imdb_id: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM show_quality_override WHERE imdb_id=?", (imdb_id,)
        ).fetchone()
        return dict(row) if row else None


def get_all_show_overrides() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM show_quality_override ORDER BY imdb_id"
        ).fetchall()
        return [dict(r) for r in rows]


def delete_show_override(imdb_id: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM show_quality_override WHERE imdb_id=?", (imdb_id,))
        conn.commit()


# ── metrics ───────────────────────────────────────────────────────────────────

def record_metric(metric: str, label: str | None = None,
                   value_int: int | None = None, value_real: float | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO metric_events (metric, label, value_int, value_real) VALUES (?, ?, ?, ?)",
            (metric, label, value_int, value_real),
        )
        conn.commit()


def get_metric_summary(metric: str, days: int = 30) -> list[dict]:
    """Aggregate counts per label over the last N days."""
    if not isinstance(days, int) or days < 0:
        raise ValueError("days must be a non-negative int")
    with _connect() as conn:
        rows = conn.execute(
            """SELECT label, COUNT(*) as count, AVG(value_real) as avg_real,
                      SUM(value_int) as sum_int
               FROM metric_events
               WHERE metric=? AND created_at > datetime('now', ?)
               GROUP BY label ORDER BY count DESC""",
            (metric, f"-{days} days"),
        ).fetchall()
        return [dict(r) for r in rows]


# ── settings (runtime overrides for .env) ─────────────────────────────────────

def get_setting(key: str) -> str | None:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def set_setting(key: str, value: str | None) -> None:
    with _connect() as conn:
        if value is None:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            conn.execute(
                """INSERT INTO settings (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     value=excluded.value,
                     updated_at=strftime('%Y-%m-%d %H:%M:%S','now')""",
                (key, value),
            )
        conn.commit()


def get_all_settings() -> dict[str, str]:
    with _connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}


def get_repair_items(limit: int = 200) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM repair_items ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_recently_unfixable_paths(hours: int = 24) -> set[str]:
    """Return paths marked unfixable within the last N hours  -  used to skip re-trying."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT path FROM repair_items
               WHERE status='unfixable'
               AND created_at > datetime('now', ?)""",
            (f"-{hours} hours",),
        ).fetchall()
        return {r["path"] for r in rows}


# ── users / multi-user ────────────────────────────────────────────────────────

def create_user(username: str, password_hash: str, role: str = "user",
                 quota_monthly: int = 0, auto_approve: bool = False) -> int:
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO users (username, password_hash, role, quota_monthly, auto_approve)
               VALUES (?, ?, ?, ?, ?)""",
            (username, password_hash, role, quota_monthly, 1 if auto_approve else 0),
        )
        return cur.lastrowid


def get_user_by_username(username: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None


def get_user(user_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None


def list_users() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def update_user(user_id: int, **fields) -> None:
    if not fields:
        return
    # Core columns always allowed; plugin migrations may add extra columns  - 
    # allow any column that actually exists in the table so plugin fields work.
    _CORE = {"password_hash", "role", "quota_monthly", "auto_approve", "enabled", "region"}
    with _connect() as conn:
        db_cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        allowed = _CORE | db_cols
        cols = [k for k in fields if k in allowed]
        if not cols:
            return
        sql = "UPDATE users SET " + ", ".join(f"{c}=?" for c in cols) + " WHERE id=?"
        vals = [fields[c] for c in cols] + [user_id]
        conn.execute(sql, vals)


def upsert_oidc_user(username: str, role: str = "user", *, issuer: str = "", subject: str = "") -> int:
    """Provision (or refresh) an OIDC-authenticated user.

    Creates the row on first sign-in with a sentinel password hash that
    cannot pass the scrypt verifier (so the local password fallback can't
    impersonate them), and updates the role on subsequent sign-ins so
    changes to the upstream groups claim take effect immediately.
    """
    if issuer or subject:
        if not issuer or not subject:
            raise ValueError("OIDC issuer and subject are required")
        import settings
        user = provision_external_user("oidc", issuer, subject, username, "oidc$disabled",
                                       (settings.get("AUTH_USERNAME", "admin"),))
        if not user.get("enabled"):
            raise ValueError("account disabled")
        update_user(user["id"], role=role)
        return user["id"]
    with _connect() as conn:
        row = conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
        if row and conn.execute("SELECT 1 FROM external_identities WHERE user_id=?",
                                (row["id"],)).fetchone():
            raise ValueError("username belongs to an externally linked account")
        if row:
            conn.execute(
                "UPDATE users SET role=? "
                "WHERE id=? AND COALESCE(role, '') <> ?",
                (role, row["id"], role),
            )
            return int(row["id"])
        # Sentinel hash: not a valid scrypt$ prefix, so _verify_hashed always
        # returns False. The OIDC flow never touches password_hash again.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "auth_source" in cols:
            cur = conn.execute(
                """INSERT INTO users (username, password_hash, role,
                                       quota_monthly, auto_approve, enabled, auth_source)
                   VALUES (?, ?, ?, 0, 1, 1, 'oidc')""",
                (username, "oidc$" + "x" * 16, role),
            )
        else:
            cur = conn.execute(
                """INSERT INTO users (username, password_hash, role,
                                       quota_monthly, auto_approve, enabled)
                   VALUES (?, ?, ?, 0, 1, 1)""",
                (username, "oidc$" + "x" * 16, role),
            )
        return int(cur.lastrowid)


def has_external_identity(user_id: int) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM external_identities WHERE user_id=?",
                            (user_id,)).fetchone() is not None


def get_user_by_external_identity(provider: str, server_id: str, subject: str) -> dict | None:
    """Native user row mapped to (provider, server_id, subject), or None."""
    with _connect() as conn:
        row = conn.execute(
            """SELECT u.* FROM external_identities e JOIN users u ON u.id = e.user_id
               WHERE e.provider=? AND e.server_id=? AND e.subject=?""",
            (provider, server_id, subject),
        ).fetchone()
        return dict(row) if row else None


def link_external_identity(user_id: int, provider: str, server_id: str, subject: str,
                            display_name: str = "") -> bool:
    """Explicitly map an external identity to an EXISTING native user.

    Used by the import/migration step only; never called from a login path.
    Idempotent: returns True if the mapping now exists for this user (new or
    already present). Raises ValueError if the user does not exist, or if the
    subject or the user is already mapped to something different. The check and
    the insert run in one write transaction, and a concurrent writer that wins
    the race is re-read so the loser gets the same answer as a serial caller."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _link_external_identity_locked(conn, user_id, provider, server_id,
                                                    subject, display_name)
            conn.execute("COMMIT")
            return result
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            # Lost a race on a UNIQUE index: classify against the committed state.
            with _connect() as c2:
                row = c2.execute(
                    "SELECT user_id FROM external_identities WHERE provider=? AND server_id=? AND subject=?",
                    (provider, server_id, subject)).fetchone()
            if row and int(row["user_id"]) == int(user_id):
                return True
            if row:
                raise ValueError("subject already linked to another user")
            raise ValueError("user already linked to a different subject")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _link_external_identity_locked(conn, user_id: int, provider: str, server_id: str,
                                    subject: str, display_name: str) -> bool:
    if not conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
        raise ValueError("unknown user_id")
    row = conn.execute(
        "SELECT user_id FROM external_identities WHERE provider=? AND server_id=? AND subject=?",
        (provider, server_id, subject),
    ).fetchone()
    if row:
        if int(row["user_id"]) == int(user_id):
            return True
        raise ValueError("subject already linked to another user")
    if conn.execute(
        "SELECT 1 FROM external_identities WHERE provider=? AND server_id=? AND user_id=?",
        (provider, server_id, user_id),
    ).fetchone():
        raise ValueError("user already linked to a different subject")
    conn.execute(
        """INSERT INTO external_identities (provider, server_id, subject, user_id, display_name)
           VALUES (?, ?, ?, ?, ?)""",
        (provider, server_id, subject, user_id, display_name),
    )
    return True


def resolve_oidc_identity(issuer: str, subject: str) -> dict | None:
    """Read-only lookup of the native user linked to an exact OIDC (issuer, subject).
    Never creates, merges or touches anything; username and email play no part."""
    if not issuer or not subject:
        return None
    return get_user_by_external_identity("oidc", issuer, subject)


def touch_oidc_login(user_id: int, issuer: str, subject: str, display_name: str = "") -> None:
    """Record an accepted OIDC sign-in. Call only after admission succeeded."""
    with _connect() as conn:
        conn.execute(
            """UPDATE external_identities SET last_login=strftime('%Y-%m-%d %H:%M:%S','now'),
               display_name=COALESCE(NULLIF(?, ''), display_name)
               WHERE provider='oidc' AND server_id=? AND subject=? AND user_id=?""",
            (display_name, issuer, subject, user_id))
    touch_user_login(user_id)


def _free_username(conn, base: str, subject: str, reserved: tuple = ()) -> str:
    """Pick a users.username that collides with nothing (case-insensitive)."""
    def taken(name: str) -> bool:
        return (name.lower() in {r.lower() for r in reserved if r}
                or conn.execute("SELECT 1 FROM users WHERE lower(username)=lower(?)",
                                (name,)).fetchone() is not None)
    base = (base or "").strip()[:48] or "user"
    if not taken(base):
        return base
    short = "".join(ch for ch in subject if ch.isalnum())[:8] or "x"
    cand = f"{base}~{short}"
    n = 2
    while taken(cand):
        cand = f"{base}~{short}{n}"
        n += 1
    return cand


def provision_external_user(provider: str, server_id: str, subject: str,
                             display_name: str, password_hash_sentinel: str,
                             reserved_usernames: tuple = ()) -> dict:
    """Return the native user mapped to the identity, creating it if needed.

    New users are role='user', auto_approve=0, quota 0, enabled=1. An existing
    native user with the same username is NEVER reused or merged: the new
    account gets a disambiguated username instead. The existing mapping (if
    any) is returned untouched, so a Jellyfin rename keeps the same native
    user and history. Insert of user + mapping is one transaction."""
    existing = get_user_by_external_identity(provider, server_id, subject)
    if existing:
        with _connect() as conn:
            conn.execute(
                """UPDATE external_identities SET display_name=?,
                   last_login=strftime('%Y-%m-%d %H:%M:%S','now')
                   WHERE provider=? AND server_id=? AND subject=?""",
                (display_name, provider, server_id, subject),
            )
        return existing
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                """SELECT user_id FROM external_identities
                   WHERE provider=? AND server_id=? AND subject=?""",
                (provider, server_id, subject),
            ).fetchone()
            if row:
                uid = int(row["user_id"])
            else:
                name = _free_username(conn, display_name, subject, reserved_usernames)
                cur = conn.execute(
                    """INSERT INTO users (username, password_hash, role, quota_monthly,
                                          auto_approve, enabled)
                       VALUES (?, ?, 'user', 0, 0, 1)""",
                    (name, password_hash_sentinel),
                )
                uid = int(cur.lastrowid)
                conn.execute(
                    """INSERT INTO external_identities
                       (provider, server_id, subject, user_id, display_name, last_login)
                       VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%d %H:%M:%S','now'))""",
                    (provider, server_id, subject, uid, display_name),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return get_user(uid)


def touch_user_login(user_id: int) -> None:
    with _connect() as conn:
        conn.execute("UPDATE users SET last_login=strftime('%Y-%m-%d %H:%M:%S','now') WHERE id=?",
                     (user_id,))


def delete_user(user_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))


def add_favorite_actor(user_id: int, person_id: int, name: str, profile_path: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO favorite_actors (user_id, person_id, name, profile_path) "
            "VALUES (?, ?, ?, ?)",
            (user_id, person_id, name, profile_path),
        )
        conn.commit()


def remove_favorite_actor(user_id: int, person_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM favorite_actors WHERE user_id=? AND person_id=?", (user_id, person_id))
        conn.commit()


def get_favorite_actors(user_id: int) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM favorite_actors WHERE user_id=? ORDER BY added_at DESC", (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_all_favorite_actors() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute("""SELECT DISTINCT f.person_id, f.name FROM favorite_actors f
            JOIN users u ON u.id=f.user_id
            WHERE u.enabled=1 AND (u.role='admin' OR u.auto_approve=1)""").fetchall()
        return [dict(r) for r in rows]


def user_count() -> int:
    with _connect() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]


# ── watchlist ─────────────────────────────────────────────────────────────────

def add_to_watchlist(user_id: int, imdb_id: str, tmdb_id: int | None,
                     media_type: str, title: str, poster_path: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO watchlist (user_id, imdb_id, tmdb_id, media_type, title, poster_path)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id, imdb_id, media_type) DO NOTHING""",
            (user_id, imdb_id, tmdb_id, media_type, title, poster_path),
        )


def remove_from_watchlist(user_id: int, imdb_id: str, media_type: str) -> None:
    with _connect() as conn:
        conn.execute(
            "DELETE FROM watchlist WHERE user_id=? AND imdb_id=? AND media_type=?",
            (user_id, imdb_id, media_type),
        )


def get_watchlist(user_id: int) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM watchlist WHERE user_id=? ORDER BY added_at DESC", (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]


# ── user_requests (approval flow) ─────────────────────────────────────────────

def create_user_request(user_id: int, imdb_id: str, tmdb_id: int | None,
                        media_type: str, title: str, seasons: list[int] | None = None,
                        status: str = "pending", request_scope: dict | None = None,
                        raw_body_sha256: str | None = None) -> int:
    seasons_str = ",".join(str(s) for s in (seasons or [])) or None
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """INSERT INTO user_requests (user_id, imdb_id, tmdb_id, media_type, title, seasons, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, imdb_id, tmdb_id, media_type, title, seasons_str, status),
            )
            rid = cur.lastrowid
            if request_scope is not None:
                import native_request_scopes as scopes
                scopes.store(conn, rid, user_id, imdb_id, tmdb_id, media_type, request_scope, raw_body_sha256)
                if status == 'approved':
                    import native_request_dispatch as dispatch
                    row = dict(conn.execute('SELECT * FROM user_requests WHERE id=?', (rid,)).fetchone())
                    dispatch.enqueue(conn, row)
            conn.execute("COMMIT")
            return rid
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def get_user_requests(user_id: int | None = None, status: str | None = None,
                       limit: int = 200) -> list[dict]:
    sql = """SELECT ur.*, u.username
             FROM user_requests ur
             JOIN users u ON u.id = ur.user_id"""
    where = []
    args: list = []
    if user_id is not None:
        where.append("ur.user_id=?")
        args.append(user_id)
    if status:
        where.append("ur.status=?")
        args.append(status)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ur.created_at DESC LIMIT ?"
    args.append(limit)
    with _connect() as conn:
        rows = conn.execute(sql, args).fetchall()
        import native_request_scopes as scopes
        result = []
        for row in rows:
            item = dict(row)
            try:
                item['request_scope'] = scopes.read(conn, item)
            except scopes.ScopeError:
                item['request_scope'] = None
            item['request_scope_state'] = 'recorded' if item['request_scope'] else 'unavailable'
            import native_request_dispatch as dispatch
            item['request_dispatch'] = dispatch.read(conn, item)
            result.append(item)
        return result


def list_user_requests_page(take: int, skip: int) -> tuple[list[dict], int]:
    """Newest-first page of user_requests (all owners) with the library status."""
    with _connect() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM user_requests").fetchone()["n"]
        rows = conn.execute(
            """SELECT ur.*, u.username, r.status AS library_status
               FROM user_requests ur
               JOIN users u ON u.id = ur.user_id
               LEFT JOIN requests r ON r.imdb_id = ur.imdb_id AND ur.imdb_id <> ''
               ORDER BY ur.created_at DESC, ur.id DESC LIMIT ? OFFSET ?""",
            (take, skip),
        ).fetchall()
        items = [dict(r) for r in rows]
    import library_status
    library_status.enrich(items)
    return items, int(total)


def library_status_by_tmdb(media_type: str, tmdb_id: int) -> str | None:
    import library_status
    row = library_status.by_tmdb([tmdb_id]).get((library_status.media_kind(media_type), tmdb_id))
    return row["status"] if row else None


def find_active_user_request(user_id: int, media_type: str, tmdb_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM user_requests
               WHERE user_id=? AND media_type=? AND tmdb_id=?
                 AND status NOT IN ('denied', 'failed')
               ORDER BY id DESC LIMIT 1""",
            (user_id, media_type, tmdb_id),
        ).fetchone()
        return dict(row) if row else None


def update_user_request_status(req_id: int, status: str, reviewed_by: int | None = None,
                                note: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE user_requests
               SET status=?, reviewed_by=?, reviewed_at=strftime('%Y-%m-%d %H:%M:%S','now'),
                   note=COALESCE(?, note)
               WHERE id=?""",
            (status, reviewed_by, note, req_id),
        )


def get_user_request(req_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM user_requests WHERE id=?", (req_id,)).fetchone()
        return dict(row) if row else None


def review_native_request(req_id: int, status: str, reviewer: int, note: str | None = None):
    """One pending decision wins; snapshot identity is checked before approval."""
    import native_request_scopes as scopes
    if status not in ('approved', 'denied'):
        raise ValueError('invalid review')
    with _connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            raw = conn.execute('SELECT * FROM user_requests WHERE id=?', (req_id,)).fetchone()
            if raw is None:
                raise KeyError('request not found')
            row = dict(raw)
            if row['status'] != 'pending':
                raise ValueError('request already reviewed')
            scope = scopes.read(conn, row) if status == 'approved' else None
            if status == 'approved' and scope is None:
                if row['media_type'] != 'movie':
                    raise scopes.ScopeError('original TV scope unavailable')
                scope = {'kind':'movie'}
            conn.execute("UPDATE user_requests SET status=?, reviewed_by=?, reviewed_at=strftime('%Y-%m-%d %H:%M:%S','now'), note=COALESCE(?,note) WHERE id=? AND status='pending'", (status,reviewer,note,req_id))
            if status == 'approved':
                import native_request_dispatch as dispatch
                dispatch.enqueue(conn, row)
            import request_intents
            request_intents.mark_native_review(conn, req_id, status == 'approved')
            conn.execute('COMMIT')
            return row, scope
        except BaseException:
            conn.execute('ROLLBACK')
            raise


def count_user_requests_this_month(user_id: int) -> int:
    with _connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM user_requests
               WHERE user_id=? AND created_at >= strftime('%Y-%m-01 00:00:00','now')""",
            (user_id,),
        ).fetchone()
        return row["n"] if row else 0


# ── wanted_movies (waiting for an acceptable-quality release) ──────────────────

def upsert_wanted_movie(imdb_id: str, tmdb_id: int | None, title: str,
                        reason: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO wanted_movies (imdb_id, tmdb_id, title, reason)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(imdb_id) DO UPDATE SET
                 title=excluded.title, reason=excluded.reason""",
            (imdb_id, tmdb_id, title, reason),
        )


def get_wanted_movies(limit: int | None = None) -> list[dict]:
    with _connect() as conn:
        sql = ("SELECT * FROM wanted_movies "
               "ORDER BY COALESCE(last_checked, '') ASC, added_at ASC")
        params: list = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def remove_wanted_movie(imdb_id: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM wanted_movies WHERE imdb_id=?", (imdb_id,))


def touch_wanted_movie(imdb_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE wanted_movies
               SET attempts = attempts + 1,
                   last_checked = strftime('%Y-%m-%d %H:%M:%S','now')
               WHERE imdb_id=?""",
            (imdb_id,),
        )


# ── playability_state ─────────────────────────────────────────────────────────

def get_playability_state(content_key: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM playability_state WHERE content_key=?", (content_key,)
        ).fetchone()
        return dict(row) if row else None


def update_playability_ok(content_key: str, provider: str) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO playability_state
               (content_key, status, last_ok_provider, last_ok_at, consecutive_failures, updated_at)
               VALUES (?, 'playable', ?, strftime('%Y-%m-%d %H:%M:%S','now'), 0,
                       strftime('%Y-%m-%d %H:%M:%S','now'))
               ON CONFLICT(content_key) DO UPDATE SET
                 status='playable',
                 last_ok_provider=excluded.last_ok_provider,
                 last_ok_at=excluded.last_ok_at,
                 consecutive_failures=0,
                 updated_at=excluded.updated_at""",
            (content_key, provider),
        )
        conn.commit()


def update_playability_fail(content_key: str, reason: str) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO playability_state
               (content_key, status, last_fail_reason, consecutive_failures, updated_at)
               VALUES (?, 'degraded', ?, 1, strftime('%Y-%m-%d %H:%M:%S','now'))
               ON CONFLICT(content_key) DO UPDATE SET
                 status='degraded',
                 last_fail_reason=excluded.last_fail_reason,
                 consecutive_failures=consecutive_failures + 1,
                 updated_at=excluded.updated_at""",
            (content_key, reason),
        )
        conn.commit()


def reset_playability_state(content_key: str) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO playability_state (content_key, status, consecutive_failures, updated_at)
               VALUES (?, 'unknown', 0, strftime('%Y-%m-%d %H:%M:%S','now'))
               ON CONFLICT(content_key) DO UPDATE SET
                 status='unknown',
                 consecutive_failures=0,
                 last_fail_reason=NULL,
                 updated_at=excluded.updated_at""",
            (content_key,),
        )
        conn.commit()


def get_degraded_items(min_failures: int = 3) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT ps.*, vi.title, vi.token, vi.strm_path
               FROM playability_state ps
               LEFT JOIN virtual_items vi ON (
                   vi.imdb_id = ps.content_key
                   OR ps.content_key LIKE
                      REPLACE(REPLACE(REPLACE(vi.imdb_id, '\\', '\\\\'), '%', '\\%'), '_', '\\_')
                      || ':%' ESCAPE '\\'
               )
               WHERE ps.status='degraded' AND ps.consecutive_failures >= ?
               ORDER BY ps.consecutive_failures DESC, ps.updated_at DESC
               LIMIT 100""",
            (min_failures,),
        ).fetchall()
        return [dict(r) for r in rows]


# ── integrity report ──────────────────────────────────────────────────────────

def _valid_imdb(imdb_id: str | None) -> bool:
    """A well-formed IMDb id: 'tt' followed by digits."""
    if not imdb_id:
        return False
    imdb_id = imdb_id.strip()
    return imdb_id.startswith("tt") and imdb_id[2:].isdigit() and len(imdb_id) > 3


def integrity_report() -> dict:
    """Read-only scan for data-integrity problems that silently break playback.

    Wrong/empty imdb_id is the leading cause of 'cache exists but no play':
    without a usable imdb_id the on-play search has nothing to look up. This
    surfaces those (and other mapping issues) before a user hits Play.
    """
    report: dict[str, list[dict]] = {
        "missing_imdb": [],        # NULL / empty / malformed imdb_id
        "missing_hash": [],        # empty info_hash or magnet
        "missing_strm_path": [],   # no .strm path recorded
        "duplicate_content": [],   # >1 token for the same imdb_id+season+episode
        "orphan_playability": [],  # playability_state row with no virtual_item
    }
    with _connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT token, title, media_type, imdb_id, info_hash, magnet, "
            "strm_path, season, episode FROM virtual_items"
        ).fetchall()]

        seen: dict[tuple, str] = {}
        for r in rows:
            brief = {"token": r["token"], "title": r["title"],
                     "imdb_id": r["imdb_id"]}
            if not _valid_imdb(r["imdb_id"]):
                report["missing_imdb"].append(brief)
            if not (r["info_hash"] or "").strip() or not (r["magnet"] or "").strip():
                report["missing_hash"].append(brief)
            if not (r["strm_path"] or "").strip():
                report["missing_strm_path"].append(brief)
            if _valid_imdb(r["imdb_id"]):
                key = (r["imdb_id"], r["season"], r["episode"])
                if key in seen:
                    report["duplicate_content"].append(
                        {**brief, "season": r["season"], "episode": r["episode"],
                         "other_token": seen[key]})
                else:
                    seen[key] = r["token"]

        ps_keys = [r["content_key"] for r in conn.execute(
            "SELECT content_key FROM playability_state").fetchall()]
        known_imdb = {r["imdb_id"] for r in rows if r["imdb_id"]}
        for ck in ps_keys:
            base = ck.split(":", 1)[0]
            if base not in known_imdb:
                report["orphan_playability"].append({"content_key": ck})

    report["counts"] = {k: len(v) for k, v in report.items()}
    report["clean"] = all(not v for k, v in report.items() if k != "counts")
    return report


def log_createtorrent(ts: float, reason: str) -> None:
    """Persist a createtorrent call so the quota counter survives restarts."""
    with _connect() as conn:
        conn.execute("INSERT INTO createtorrent_log (ts, reason) VALUES (?, ?)", (ts, reason))
        conn.commit()
        # Prune entries older than 2 hours to keep the table small.
        conn.execute("DELETE FROM createtorrent_log WHERE ts < ?", (ts - 7200,))
        conn.commit()


def get_createtorrent_log(since_ts: float) -> list[tuple[float, str]]:
    """Return all createtorrent entries after since_ts as (ts, reason) tuples."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT ts, reason FROM createtorrent_log WHERE ts >= ? ORDER BY ts",
            (since_ts,),
        ).fetchall()
    return [(r["ts"], r["reason"]) for r in rows]


# Search observability and durable alternate candidates

def start_search_run(content_key: str, title: str, media_type: str,
                     season: int | None, episode: int | None,
                     trigger_name: str) -> int:
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO search_runs
               (content_key, title, media_type, season, episode, trigger_name)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (content_key, title, media_type, season, episode, trigger_name),
        )
        conn.commit()
        return int(cur.lastrowid)


def finish_search_run(run_id: int, status: str, sources: dict,
                      counts: dict, error: str | None = None,
                      chosen_hash: str | None = None,
                      chosen_source: str | None = None) -> None:
    import json
    with _connect() as conn:
        conn.execute(
            """UPDATE search_runs SET status=?, sources_json=?, counts_json=?,
                   error=?, chosen_hash=COALESCE(?, chosen_hash),
                   chosen_source=COALESCE(?, chosen_source),
                   finished_at=strftime('%Y-%m-%d %H:%M:%S','now')
               WHERE id=?""",
            (status, json.dumps(sources, sort_keys=True),
             json.dumps(counts, sort_keys=True), error,
             chosen_hash, chosen_source, run_id),
        )
        conn.commit()


def mark_latest_search_choice(content_key: str, info_hash: str,
                              source: str | None, run_id: int | None = None) -> None:
    with _connect() as conn:
        if run_id is None:
            conn.execute(
                """UPDATE search_runs SET chosen_hash=?, chosen_source=?
                   WHERE id=(SELECT id FROM search_runs WHERE content_key=?
                             ORDER BY id DESC LIMIT 1)""",
                (info_hash.lower(), source, content_key),
            )
        else:
            conn.execute('UPDATE search_runs SET chosen_hash=?, chosen_source=? WHERE id=? AND content_key=?',
                         (info_hash.lower(), source, run_id, content_key))
        conn.commit()


def record_source_query(source: str, result_count: int, latency_seconds: float,
                        success: bool, error: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO source_query_stats
               (source, query_count, success_count, result_count, error_count,
                total_latency, consecutive_errors, last_error, last_queried, last_success)
               VALUES (?, 1, ?, ?, ?, ?, ?, ?,
                       strftime('%Y-%m-%d %H:%M:%S','now'),
                       CASE WHEN ? THEN strftime('%Y-%m-%d %H:%M:%S','now') ELSE NULL END)
               ON CONFLICT(source) DO UPDATE SET
                 query_count=query_count+1,
                 success_count=success_count+excluded.success_count,
                 result_count=result_count+excluded.result_count,
                 error_count=error_count+excluded.error_count,
                 total_latency=total_latency+excluded.total_latency,
                 consecutive_errors=CASE WHEN ? THEN 0 ELSE consecutive_errors+1 END,
                 last_error=excluded.last_error,
                 last_queried=excluded.last_queried,
                 last_success=COALESCE(excluded.last_success, last_success)""",
            (source, int(success), int(result_count), int(not success),
             float(latency_seconds), 0 if success else 1, error,
             int(success), int(success)),
        )
        conn.commit()


def get_source_query_stats() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT *,
                      CASE WHEN query_count > 0 THEN total_latency/query_count ELSE 0 END AS avg_latency,
                      CASE WHEN query_count > 0 THEN CAST(result_count AS REAL)/query_count ELSE 0 END AS avg_results
               FROM source_query_stats
               ORDER BY consecutive_errors ASC,
                        CASE WHEN query_count > 0 THEN CAST(success_count AS REAL)/query_count ELSE 0 END DESC,
                        avg_latency ASC"""
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_release_candidates(content_key: str, candidates: list[dict]) -> None:
    with _connect() as conn:
        for row in candidates:
            conn.execute(
                """INSERT INTO release_candidates
                   (content_key, info_hash, protocol, magnet, nzb_url, title,
                    source, quality, size_gb, seeders, rank_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(content_key, info_hash, protocol) DO UPDATE SET
                     magnet=excluded.magnet,
                     nzb_url=excluded.nzb_url,
                     title=excluded.title,
                     source=excluded.source,
                     quality=excluded.quality,
                     size_gb=excluded.size_gb,
                     seeders=excluded.seeders,
                     rank_order=excluded.rank_order,
                     last_seen=strftime('%Y-%m-%d %H:%M:%S','now'),
                     state=CASE WHEN release_candidates.state='rejected'
                                THEN 'rejected' ELSE 'candidate' END""",
                (content_key, row["info_hash"].lower(), row.get("protocol") or "torrent",
                 row.get("magnet"), row.get("nzb_url"), row.get("title"),
                 row.get("source"), row.get("quality"), row.get("size_gb"),
                 row.get("seeders"), row.get("rank_order")),
            )
        conn.commit()


def mark_candidate_cached(content_key: str, info_hash: str,
                          provider: str | None) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE release_candidates SET cached_provider=?
               WHERE content_key=? AND info_hash=?""",
            (provider, content_key, info_hash.lower()),
        )
        conn.commit()


def mark_candidate_selected(content_key: str, info_hash: str,
                            source: str | None = None, run_id: int | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE release_candidates SET state='selected', reject_reason=NULL,
                   last_tried=strftime('%Y-%m-%d %H:%M:%S','now')
               WHERE content_key=? AND info_hash=?""",
            (content_key, info_hash.lower()),
        )
        conn.commit()
    if run_id is None:
        mark_latest_search_choice(content_key, info_hash, source)
    else:
        mark_latest_search_choice(content_key, info_hash, source, run_id=run_id)


def record_episode_selection(run_id: int, content_key: str, info_hash: str,
                             protocol: str, outcome: str, proof: dict | None = None) -> None:
    """Finite reason codes and validated file metadata only, never provider URLs/errors."""
    import episode_selection
    import json
    import re
    if (type(run_id) is not int or run_id <= 0 or outcome not in episode_selection.OUTCOMES
            or protocol not in ('torrent', 'usenet')
            or not re.fullmatch(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}', info_hash)):
        raise ValueError('episode selection outcome values')
    body = None
    if proof is not None:
        value = episode_selection.validate_proof(proof)
        if value['info_hash'] != info_hash.lower() or content_key != f"{value['imdb_id']}:S{value['season']:02d}E{value['episode']:02d}":
            raise ValueError('selection proof/content mismatch')
        body = json.dumps(value, sort_keys=True)
    with _connect() as conn:
        if conn.execute('SELECT 1 FROM search_runs WHERE id=? AND content_key=?', (run_id, content_key)).fetchone() is None:
            raise ValueError('selection run/content mismatch')
        conn.execute('''INSERT INTO episode_selection_outcomes
                     (run_id,content_key,info_hash,protocol,outcome,file_proof)
                     VALUES (?,?,?,?,?,?) ON CONFLICT(run_id,info_hash,protocol)
                     DO UPDATE SET outcome=excluded.outcome,file_proof=excluded.file_proof,
                     updated_at=strftime('%Y-%m-%d %H:%M:%S','now')''',
                     (run_id, content_key, info_hash.lower(), protocol, outcome, body))
        conn.commit()


def reject_release_candidate(content_key: str, info_hash: str,
                             reason: str) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO release_candidates
               (content_key, info_hash, state, reject_reason, last_tried)
               VALUES (?, ?, 'rejected', ?, strftime('%Y-%m-%d %H:%M:%S','now'))
               ON CONFLICT(content_key, info_hash, protocol) DO UPDATE SET
                 state='rejected', reject_reason=excluded.reject_reason,
                 last_tried=excluded.last_tried""",
            (content_key, info_hash.lower(), reason),
        )
        conn.commit()


def save_candidate_file_match(content_key: str, info_hash: str,
                              file_id: int, file_name: str | None) -> None:
    with _connect() as conn:
        conn.execute(
            """UPDATE release_candidates SET file_id=?, file_name=?
               WHERE content_key=? AND info_hash=?""",
            (file_id, file_name, content_key, info_hash.lower()),
        )
        conn.commit()


def get_rejected_candidate_hashes(content_key: str) -> set[str]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT info_hash FROM release_candidates WHERE content_key=? AND state='rejected'",
            (content_key,),
        ).fetchall()
    return {r["info_hash"].lower() for r in rows}


def get_alternate_candidates(content_key: str, limit: int = 5) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """SELECT * FROM release_candidates
               WHERE content_key=? AND state!='rejected' AND protocol='torrent'
                 AND magnet IS NOT NULL
               ORDER BY CASE WHEN cached_provider='torbox' THEN 0
                             WHEN cached_provider IS NOT NULL THEN 1 ELSE 2 END,
                        rank_order ASC, last_seen DESC LIMIT ?""",
            (content_key, max(1, int(limit))),
        ).fetchall()
    return [dict(r) for r in rows]


def get_search_trace(content_key: str) -> dict:
    import json
    with _connect() as conn:
        run = conn.execute(
            "SELECT * FROM search_runs WHERE content_key=? ORDER BY id DESC LIMIT 1",
            (content_key,),
        ).fetchone()
        candidates = conn.execute(
            """SELECT info_hash, protocol, title, source, quality, size_gb,
                      seeders, rank_order, cached_provider, state, reject_reason,
                      file_id, file_name, last_seen, last_tried
               FROM release_candidates WHERE content_key=?
               ORDER BY CASE state WHEN 'selected' THEN 0 WHEN 'candidate' THEN 1 ELSE 2 END,
                        rank_order ASC LIMIT 30""",
            (content_key,),
        ).fetchall()
        selection = conn.execute(
            '''SELECT info_hash,protocol,outcome,file_proof,updated_at
               FROM episode_selection_outcomes WHERE run_id=? AND content_key=?
               ORDER BY info_hash,protocol''',
            (run['id'] if run else -1, content_key),
        ).fetchall()
    run_dict = dict(run) if run else None
    if run_dict:
        for key in ("sources_json", "counts_json"):
            raw = run_dict.pop(key, None)
            run_dict[key[:-5]] = json.loads(raw) if raw else {}
    return {"run": run_dict, "candidates": [dict(r) for r in candidates],
            "selection": [dict(r) for r in selection]}


def record_identity_repair(token: str, old_imdb_id: str | None,
                           new_imdb_id: str | None, old_season: int | None,
                           new_season: int | None, old_episode: int | None,
                           new_episode: int | None, method: str,
                           confidence: float, status: str,
                           detail: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            """INSERT INTO identity_repairs
               (token, old_imdb_id, new_imdb_id, old_season, new_season,
                old_episode, new_episode, method, confidence, status, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (token, old_imdb_id, new_imdb_id, old_season, new_season,
             old_episode, new_episode, method, confidence, status, detail),
        )
        conn.commit()


def get_identity_repair_summary() -> dict:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS count FROM identity_repairs GROUP BY status"
        ).fetchall()
        pending = conn.execute(
            """SELECT * FROM identity_repairs WHERE status='review'
               ORDER BY created_at DESC LIMIT 100"""
        ).fetchall()
    return {"counts": {r["status"]: r["count"] for r in rows},
            "review": [dict(r) for r in pending]}


def get_provider_cache_status(provider: str,
                              hashes: list[str]) -> tuple[set[str], set[str]]:
    """Return fresh known-cached and known-uncached hash sets."""
    if not hashes:
        return set(), set()
    normalized = list(dict.fromkeys(value.lower() for value in hashes if value))
    cached: set[str] = set()
    uncached: set[str] = set()
    with _connect() as conn:
        for start in range(0, len(normalized), 500):
            chunk = normalized[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""SELECT info_hash, cached FROM provider_cache_status
                    WHERE provider=? AND expires_at > datetime('now')
                      AND info_hash IN ({placeholders})""",
                [provider, *chunk],
            ).fetchall()
            for row in rows:
                (cached if row["cached"] else uncached).add(row["info_hash"])
    return cached, uncached


def set_provider_cache_status(provider: str, cached_hashes: set[str],
                              checked_hashes: list[str],
                              positive_ttl_seconds: int = 3600,
                              negative_ttl_seconds: int = 600) -> None:
    cached_lower = {value.lower() for value in cached_hashes}
    with _connect() as conn:
        for info_hash in dict.fromkeys(value.lower() for value in checked_hashes if value):
            is_cached = info_hash in cached_lower
            ttl = positive_ttl_seconds if is_cached else negative_ttl_seconds
            conn.execute(
                """INSERT INTO provider_cache_status
                   (provider, info_hash, cached, checked_at, expires_at)
                   VALUES (?, ?, ?, strftime('%Y-%m-%d %H:%M:%S','now'),
                           datetime('now', ?))
                   ON CONFLICT(provider, info_hash) DO UPDATE SET
                     cached=excluded.cached, checked_at=excluded.checked_at,
                     expires_at=excluded.expires_at""",
                (provider, info_hash, int(is_cached), f"+{ttl} seconds"),
            )
        conn.commit()
