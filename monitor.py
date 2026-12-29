"""Series monitoring and movie sync  -  periodic tasks running alongside the webhook."""

import glob
import logging
import os
import re
import threading
from datetime import date

import blacklist
import db
import playback_guard
import seerr
import tmdb
import torbox
import torrentio
import zilean
import search_engine
import settings as _settings
import config as _cfg
from config import MEDIA_PATH

log = logging.getLogger(__name__)

_TODAY = lambda: date.today().isoformat()  # noqa: E731
_wanted_search_lock = threading.Lock()
_PLACEHOLDER_TITLE_RE = re.compile(r"^(?:tt\d{6,10}|tmdb[:_ -]?\d+)$", re.IGNORECASE)


# ── Filesystem helpers ────────────────────────────────────────────────────────

def _series_dir(title: str, imdb_id: str | None = None) -> str | None:
    """Return the series folder that best matches title, or None.

    With an imdb_id, a folder whose tvshow.nfo names another show is never
    returned. "The Traitors" matches the US folder, the UK "The Traitors
    (2022)" and "The Traitors Uncloaked"; without this, whichever one listdir
    yields first would answer for all of them.
    """
    base = os.path.join(MEDIA_PATH, "series")
    if not os.path.isdir(base):
        return None
    needle = title[:12].lower()
    if imdb_id:
        from pathlib import Path
        import strm_generator
    fallback = None
    for entry in os.listdir(base):
        if needle not in entry.lower():
            continue
        path = os.path.join(base, entry)
        if not imdb_id:
            return path
        folder_imdb = strm_generator._series_folder_imdb(Path(path))
        if folder_imdb == imdb_id:
            return path
        if folder_imdb is None and fallback is None:
            fallback = path
    return fallback


# Exact episode tag of a file Mycelium wrote. A substring test such as "s01e10"
# in a name also matched S01E100-S01E109, so a lost E10 stayed "found" and was
# never searched again while any E10x existed. Seasons may run to four digits
# (House Hunters International S157, year seasons S2024), so the season group
# is wider than the shared parser's and anchored on its left.
_EPISODE_TAG_RE = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,4})[Ee](\d{1,4})(?!\d)")


def strm_exists_episode(title: str, season: int, episode: int,
                        imdb_id: str | None = None) -> bool:
    if imdb_id and db.get_virtual_item_by_episode(imdb_id, season, episode):
        return True
    folder = _series_dir(title, imdb_id)
    if not folder:
        return False
    patterns = {
        os.path.join(folder, f"Season {season:02d}", "*.strm"),
        os.path.join(folder, f"Season {season}", "*.strm"),
    }
    wanted = (int(season), int(episode))
    for pattern in patterns:
        for path in glob.glob(pattern):
            m = _EPISODE_TAG_RE.search(os.path.basename(path))
            if m and (int(m.group(1)), int(m.group(2))) == wanted:
                return True
    return False


def strm_exists_movie(title: str) -> bool:
    base = os.path.join(MEDIA_PATH, "movies")
    if not os.path.isdir(base):
        return False
    needle = title[:12].lower()
    for entry in os.listdir(base):
        if needle in entry.lower():
            if glob.glob(os.path.join(base, entry, "*.strm")):
                return True
    return False


# ── Series monitoring ─────────────────────────────────────────────────────────

def _stored_seasons(row: dict) -> list[int]:
    return [int(s) for s in (row.get("seasons") or "").split(",") if s.strip().isdigit()]


def _active(existing: dict | None) -> bool:
    return bool(existing) and existing.get("status") == "active"


def shared_policy(existing: dict | None, mode: str, seasons: list[int]) -> tuple[str, list[int]]:
    """The mode and seasons to store when a request asks for (mode, seasons).

    One monitored_series row serves every requester of a show, so a later request never narrows
    what an earlier one already monitors on an active row:
      selected  adds its seasons to an all or selected row; on a future row the row becomes
                selected with this request's seasons, and shared_future_from keeps the future
                coverage;
      future    leaves an all or selected row's mode and seasons as they are (shared_future_from
                records its coverage on a selected row), and adds its seasons to a future row;
      all       stores all, with the seasons of both.
    With no active row the request stores what it asked for."""
    if not _active(existing):
        return mode, list(seasons)
    row_mode, stored = existing.get("monitor_mode") or "all", _stored_seasons(existing)
    if mode == "future" and row_mode != "future":
        return row_mode, stored or list(seasons)
    if mode == "selected" and row_mode == "future":
        # A future row lists every season; only the chosen ones are monitored in full.
        return "selected", sorted(set(seasons))
    return ("all" if mode == "all" else row_mode), sorted(set(stored) | set(seasons))


def shared_start(existing: dict | None, mode: str, starts_on: str | None) -> str | None:
    """The start date to store with a future request: never later than an active future row's own,
    so episodes an earlier request is waiting for stay wanted. Other modes do not set a date."""
    if mode != "future" or starts_on is None:
        return starts_on
    if not _active(existing) or existing.get("monitor_mode") != "future":
        return starts_on
    return min(starts_on, existing.get("added_at_date") or starts_on)


def shared_future_from(existing: dict | None, mode: str, starts_on: str | None) -> str | None:
    """The date from which a selected row also monitors every other season, or None.

    A selected row and a future request cover different things: the chosen seasons in full, and
    whatever airs from a date in any season. The row keeps both, whichever request came first,
    and the earliest date wins. An all row needs no date, and a future row carries its own."""
    if not _active(existing) or mode == "all":
        return None
    row_mode, held = existing.get("monitor_mode") or "all", existing.get("future_from")
    if row_mode == "selected":
        if mode == "future":
            return min(held or starts_on or _TODAY(), starts_on or _TODAY())
        return held
    if row_mode == "future" and mode == "selected":
        return existing.get("added_at_date") or _TODAY()
    return None


def shared_request(existing: dict | None, mode: str, seasons: list[int],
                   starts_on: str | None) -> tuple[str, list[int], str | None, str | None]:
    """What a request stores on the shared row; the merge for db.upsert_monitored_series."""
    stored_mode, stored_seasons = shared_policy(existing, mode, seasons)
    return (stored_mode, stored_seasons, shared_start(existing, mode, starts_on),
            shared_future_from(existing, mode, starts_on))


def shared_processed(existing: dict | None, mode: str, seasons: list[int],
                     starts_on: str | None) -> tuple[str, list[int], str | None, str | None]:
    """What processing a show stores on the shared row; the merge for db.upsert_monitored_series.

    Processing one request's seasons adds them to an active row and never drops a season another
    request monitors. A selected or future row also keeps its mode, and no start date is written,
    so a processed release does not widen the row to every season. A selected row that also
    monitors future episodes is left exactly as it is: an episode fetched for the future part
    must not turn its whole season into a chosen one."""
    if not _active(existing):
        return mode, list(seasons), None, None
    row_mode, held = existing.get("monitor_mode") or "all", existing.get("future_from")
    if row_mode == "selected" and held:
        return row_mode, _stored_seasons(existing) or list(seasons), None, held
    seasons = sorted(set(_stored_seasons(existing)) | set(seasons))
    if row_mode in ("selected", "future"):
        return row_mode, seasons, None, held if row_mode == "selected" else None
    return mode, seasons, None, None


def _sync_row(imdb_id: str, tmdb_id: int, title: str, seasons: list[int], mode: str,
              since: str | None, future_from: str | None) -> None:
    """Refresh the wanted list for one stored row, in the terms the row was stored with."""
    if mode == "all":
        _sync_wanted(imdb_id, tmdb_id, title, seasons)
        return
    _sync_wanted(imdb_id, tmdb_id, title, seasons, monitor_mode=mode, since=since)
    if mode != "selected" or not future_from:
        return
    # Chosen seasons in full above; every other season only from the future date.
    show = tmdb.get_show_info(tmdb_id)
    total = (show or {}).get("number_of_seasons") or 0
    others = [s for s in range(1, total + 1) if s not in seasons]
    if others:
        _sync_wanted(imdb_id, tmdb_id, title, others, monitor_mode="future", since=future_from)


def add_series(imdb_id: str, title: str, seasons: list[int]) -> None:
    """Call this after a series is processed to start monitoring it."""
    if _PLACEHOLDER_TITLE_RE.fullmatch(str(title or "").strip()):
        try:
            import strm_generator
            canonical = strm_generator._canonical_series_folder(imdb_id)
            if canonical:
                title = canonical
        except Exception as exc:
            log.debug("Monitor: canonical title lookup failed for %s: %s", imdb_id, exc)
    tmdb_id = tmdb.find_by_imdb(imdb_id, kind="tv")
    stored = db.upsert_monitored_series(imdb_id, tmdb_id, title, seasons, merge=shared_processed)
    mode, since, future_from = "all", None, None
    if isinstance(stored, dict):
        mode, since = stored.get("monitor_mode") or "all", stored.get("added_at_date")
        future_from = stored.get("future_from")
        seasons = _stored_seasons(stored) or seasons
    if tmdb_id:
        _sync_row(imdb_id, tmdb_id, title, seasons, mode, since, future_from)
    log.info("Monitor: added series %s (%s), monitoring seasons %s (%s)", title, imdb_id, seasons, mode)


def _sync_wanted(imdb_id: str, tmdb_id: int, title: str, seasons: list[int],
                 monitor_mode: str = "all", since: str | None = None) -> None:
    """Refresh the wanted-episode list for the monitored seasons.

    monitor_mode:
      all      -  every episode of the monitored seasons (back-catalog included)
      future   -  only episodes airing on/after `since` (the date the series was
                added); already-aired episodes are not monitored
      selected -  same as all, but `seasons` already contains only the chosen ones
    """
    today = _TODAY()
    cutoff = since or today
    for season in seasons:
        episodes = tmdb.get_season_episodes(tmdb_id, season)
        valid_episodes = [
            int(ep["episode_number"])
            for ep in episodes
            if ep.get("episode_number")
        ]
        for ep in episodes:
            ep_num = ep.get("episode_number")
            air_date = ep.get("air_date") or None
            if not ep_num:
                continue
            if monitor_mode == "future":
                # Skip anything that aired before we started monitoring.
                if not air_date or air_date < cutoff:
                    continue
            if air_date and air_date > today:
                db.upsert_wanted_episode(imdb_id, tmdb_id, title, season, ep_num, air_date)
                db.mark_episode_status(imdb_id, season, ep_num, "not_aired")
                continue
            if strm_exists_episode(title, season, ep_num, imdb_id=imdb_id):
                db.upsert_wanted_episode(imdb_id, tmdb_id, title, season, ep_num, air_date)
                db.mark_episode_status(imdb_id, season, ep_num, "found")
            else:
                db.upsert_wanted_episode(imdb_id, tmdb_id, title, season, ep_num, air_date)
                db.mark_episode_status(imdb_id, season, ep_num, "wanted")
        if valid_episodes:
            removed = db.mark_metadata_removed_episodes(imdb_id, season, valid_episodes)
            if removed:
                log.warning(
                    "Monitor: marked %d stale metadata episode row(s) for %s S%02d",
                    removed, title, season,
                )


def _check_one_series(series: dict) -> None:
    """Refresh one monitored series: resolve TMDB id, detect new seasons,
    refresh its wanted-episode list. Split out of run_series_check so a
    failure on one series (network error, bad TMDB response, ...) can't
    abort the whole batch - the caller wraps this in try/except per series."""
    imdb_id = series["imdb_id"]
    title = series["title"]
    tmdb_id = series["tmdb_id"]
    seasons = [int(s) for s in (series["seasons"] or "1").split(",") if s.strip().isdigit()]
    monitor_mode = series.get("monitor_mode") or "all"
    since = series.get("added_at_date")

    # Resolve TMDB ID if missing
    if not tmdb_id:
        tmdb_id = tmdb.find_by_imdb(imdb_id, kind="tv")
        if tmdb_id:
            db.update_monitored_series(series["id"], tmdb_id=tmdb_id)

    if not tmdb_id:
        log.warning("Monitor: no TMDB ID for %s; skipping", title)
        db.update_monitored_series(series["id"])
        return

    # Detect new seasons via TMDB. For 'selected' mode we never auto-expand  -
    # the user picked specific seasons. For 'all' and 'future' we pick up new
    # seasons as they're announced.
    if monitor_mode != "selected":
        show = tmdb.get_show_info(tmdb_id)
        if show:
            total = show.get("number_of_seasons") or 0
            new_seasons = [s for s in range(1, total + 1) if s not in seasons]
            if new_seasons:
                log.info("Monitor: new season(s) %s detected for %s", new_seasons, title)
                seasons = sorted(set(seasons) | set(new_seasons))
                db.update_monitored_series(series["id"], seasons=seasons)

    # Refresh wanted list (mode-aware)
    _sync_row(imdb_id, tmdb_id, title, seasons, monitor_mode, since, series.get("future_from"))
    db.update_monitored_series(series["id"])


def refresh_monitored_series() -> None:
    """Refresh episode metadata and detect new seasons."""
    if playback_guard.defer("series_check"):
        return
    log.info("Monitor: starting series metadata refresh")

    series_batch = max(1, int(os.environ.get("MONITORED_SERIES_BATCH", "250") or "250"))
    for series in db.get_monitored_series(status="active", limit=series_batch):
        title = series["title"]
        try:
            _check_one_series(series)
        except Exception as exc:
            log.error("Monitor: series check failed for %s: %s", title, exc)
            # last_checked orders attempts, not successful refreshes. Without
            # recording a failed attempt, a full batch of failures can keep
            # every later item out of all subsequent batches.
            try:
                db.update_monitored_series(series["id"])
            except Exception:
                log.warning("Monitor: could not record series check attempt")
    log.info("Monitor: series metadata refresh complete")


def search_wanted_episodes(fresh_only: bool = False) -> None:
    """Retry a bounded, age-aware batch of missing episodes."""
    if not _wanted_search_lock.acquire(blocking=False):
        log.info("Monitor: wanted episode search already running, skipping overlap")
        return
    try:
        _search_wanted_episodes_locked(fresh_only=fresh_only)
    finally:
        _wanted_search_lock.release()


def _search_wanted_episodes_locked(fresh_only: bool = False) -> None:
    lane = "fresh" if fresh_only else "regular"
    log.info("Monitor: starting %s wanted episode search", lane)
    today = _TODAY()
    if fresh_only:
        episode_batch = max(1, int(_settings.get(
            "WANTED_FRESH_BATCH", _cfg.WANTED_FRESH_BATCH)))
        retry_delay = max(0.0, float(os.environ.get(
            "WANTED_FRESH_DELAY_SEC", "1") or "1"))
    else:
        episode_batch = max(1, int(os.environ.get("WANTED_EPISODE_BATCH", "50") or "50"))
        retry_delay = max(0.0, float(os.environ.get("WANTED_EPISODE_DELAY_SEC", "2") or "2"))

    # Runs before reconcile so a promoted row already in the library is
    # marked found instead of searched.
    promoted = db.promote_aired_episodes(today)
    if promoted:
        log.info("Monitor: %d episode(s) aired since their show's last metadata "
                 "refresh; now wanted", promoted)

    reconciled = db.reconcile_wanted_episodes()
    if reconciled:
        log.info("Monitor: reconciled %d wanted episode(s) already in the virtual library",
                 reconciled)

    # Search runs independently from the slower metadata refresh. Provider
    # discovery and TorBox cache checks do not read CDN media bytes, so active
    # playback must not strand newly-aired episodes until the next 6h cycle.
    import processor
    import time
    catbox_mode = _settings.get("CATBOX_MODE", False)
    if fresh_only:
        wanted = db.get_fresh_wanted_episodes(
            limit=episode_batch,
            window_days=int(_settings.get(
                "WANTED_FRESH_WINDOW_DAYS", _cfg.WANTED_FRESH_WINDOW_DAYS)),
        )
    else:
        wanted = db.get_wanted_episodes(max_attempts=10_000, limit=episode_batch)
    for ep in wanted:
        air_date = ep.get("air_date")
        if air_date and air_date > today:
            db.mark_episode_status(ep["imdb_id"], ep["season"], ep["episode"], "not_aired")
            continue
        if strm_exists_episode(ep["title"], ep["season"], ep["episode"],
                               imdb_id=ep["imdb_id"]):
            db.mark_episode_status(ep["imdb_id"], ep["season"], ep["episode"], "found")
            continue
        if not catbox_mode:
            usage = torbox.createtorrent_usage()
            if usage["count"] >= torbox._CREATETORRENT_LIMIT_HOUR - 2:
                log.info("Monitor: createtorrent budget low (%d/%d)  -  pausing episode retries",
                         usage["count"], torbox._CREATETORRENT_LIMIT_HOUR)
                break
        try:
            _retry_episode(ep)
        except processor.RateLimited:
            log.info("Monitor: rate limited  -  pausing episode retries until next run")
            break
        except Exception as exc:
            # One bad episode (network error, unexpected API shape, ...) must
            # not abort retries for every other wanted episode this cycle.
            log.error("Monitor: retry failed for %s S%02dE%02d: %s",
                      ep["title"], ep["season"], ep["episode"], exc)
        if retry_delay > 0:
            time.sleep(retry_delay)

    log.info("Monitor: %s wanted episode search complete", lane)


def run_series_check() -> None:
    """Manual/backfill compatibility wrapper for refresh plus wanted search."""
    refresh_monitored_series()
    search_wanted_episodes()


def run_series_backfill() -> dict:
    """Import all series from Sonarr, then run a full series check to create .strm files.
    Combines import_sonarr + run_series_check in one shot.
    Returns a summary dict."""
    import arr_import
    summary: dict = {"import": {}, "check": "done"}
    try:
        result = arr_import.import_sonarr(only_monitored=True)
        summary["import"] = {
            "added": result.get("added", 0),
            "skipped": result.get("skipped", 0),
            "errors": result.get("errors", 0),
        }
        log.info("run_series_backfill: sonarr import done  -  %s", summary["import"])
    except Exception as exc:
        log.error("run_series_backfill: sonarr import failed: %s", exc)
        summary["import"] = {"error": str(exc)}
    run_series_check()
    return summary


def _safe_episode_nzbs(candidates: list, expected_title: str,
                       require_title: bool, label: str) -> list:
    """Keep unverifiable NZBs out after every cached torrent failed file sanity.

    A numbered NZB cannot be inspected before TorBox fetches it. If cached
    torrents for the same lookup all proved to be the wrong episode, the shared
    SxxEyy label is ambiguous and the NZB must also carry the current metadata
    title before it is safe to add.
    """
    nzbs = [item for item in candidates if item.is_usenet and item.nzb_url]
    if not require_title:
        return nzbs
    verified = [
        item for item in nzbs
        if expected_title and torrentio._episode_title_match(item, expected_title)
    ]
    if len(verified) != len(nzbs):
        log.warning(
            "Monitor: rejected %d unverifiable NZB candidate(s) for %s after "
            "cached torrent file-sanity failures",
            len(nzbs) - len(verified), label,
        )
    return verified


def _episode_requires_title_verification(candidates: list, expected_title: str,
                                         sanity_rejected: bool) -> bool:
    """Return true when a numbered fallback is not enough to prove identity."""
    if sanity_rejected:
        return True
    return bool(
        expected_title
        and not torrentio.has_episode_title_match(candidates, expected_title)
    )


def _episode_title_verified_candidates(candidates: list, expected_title: str,
                                       required: bool) -> list:
    """Keep only candidates that prove the current episode title when required."""
    if not required:
        return candidates
    if not expected_title:
        return []
    return [
        item for item in candidates
        if torrentio._episode_title_match(item, expected_title)
    ]


def _retry_episode(ep: dict) -> bool:
    """Search + add one episode. Returns True if added. Raises processor.RateLimited
    when the TorBox createtorrent budget is gone (so the caller can pause)."""
    import processor
    imdb_id, title, season, episode = ep["imdb_id"], ep["title"], ep["season"], ep["episode"]
    log.info("Monitor: searching %s S%02dE%02d (attempt %d)", title, season, episode, ep["attempt_count"] + 1)
    db.increment_episode_attempt(ep["id"])

    search_override = processor._episode_search_override(imdb_id, season, episode)
    trace = {}
    candidates = search_engine.search_candidates(
        "series", imdb_id, title, season=season, episode=episode,
        override=search_override,
        trigger="wanted_episode", prowlarr_on_cache_miss=True, trace=trace)
    ckey = search_engine.content_key(imdb_id, season, episode)
    run_id = trace.get("run_id")
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("wanted selection requires its exact search run")

    def outcome(candidate, status, proof=None):
        db.record_episode_selection(run_id, ckey, candidate.info_hash,
                                    candidate.protocol, status, proof=proof)

    for candidate in candidates:
        outcome(candidate, "not_evaluated")

    # In catbox mode: write a lazy .strm for the best cached release.
    # TorBox add is deferred until first playback  -  no quota consumed here.
    if _settings.get("CATBOX_MODE", False):
        import release_sanity

        sanity_rejected_cached = False

        def _cached_torrents(items: list) -> list:
            nonlocal sanity_rejected_cached
            torrents = [s for s in items if not s.is_usenet]
            try:
                cache_results = search_engine.cache_map(ckey, torrents)
            except Exception:
                for item in torrents:
                    outcome(item, "provider_error")
                raise
            hashes = cache_results.get("torbox", set())
            cached_before_sanity = [s for s in torrents if s.info_hash in hashes]
            for item in torrents:
                if item not in cached_before_sanity:
                    outcome(item, "notcached")
            cached = release_sanity.filter_cached(
                cached_before_sanity, kind="episode", season=season, episode=episode,
                imdb_id=imdb_id, label=f"{title} S{season:02d}E{episode:02d}")
            sanity_rejected_cached = len(cached) < len(cached_before_sanity)
            for item in cached_before_sanity:
                if item not in cached:
                    outcome(item, "file_refusal")
            return cached

        cached = _cached_torrents(candidates)
        expected_title = str(search_override.get("episode_title") or "")
        require_title = _episode_requires_title_verification(
            candidates, expected_title, sanity_rejected_cached
        )
        legacy = _episode_title_verified_candidates(cached, expected_title, require_title)
        # A generic pack needs positive selected-file evidence. A missing
        # listing or the existing sanity check's fail-open result is not proof.
        needs_proof = [s for s in cached if s.is_season_pack or s not in legacy]
        entries = {}
        listing_error = False
        if needs_proof:
            try:
                entries = torbox.check_cached_files([s.info_hash for s in needs_proof], list_files=True, raise_on_error=True)
            except Exception:
                listing_error = True
                for item in needs_proof:
                    outcome(item, "provider_error")
        import episode_selection
        proofs = {}
        admitted = []
        for item in cached:
            proof = None
            if item in needs_proof:
                if listing_error:
                    outcome(item, "provider_error")
                    continue
                proof, reason = episode_selection.prove_file(
                    item, entries.get(item.info_hash.lower()), imdb_id=imdb_id,
                    show_title=title, season=season, episode=episode,
                    episode_title=expected_title)
                if proof is None:
                    outcome(item, reason)
                    continue
                proofs[item.info_hash] = proof
            admitted.append(item)
            outcome(item, "eligible", proof)
        cached = admitted
        best = cached[0] if cached else None
        if best:
            import strm_generator
            proof = proofs.get(best.info_hash)
            proof_kwargs = {"episode_file_proof": proof} if proof is not None else {}
            try:
                written = strm_generator.create_lazy_episode_strm(
                    info_hash=best.info_hash,
                    magnet=best.magnet,
                    title=title,
                    season=season,
                    episode=episode,
                    imdb_id=imdb_id,
                    quality=best.quality,
                    source=best.source,
                    size_gb=best.size_gb,
                    preload_first=False,
                    **proof_kwargs,
                )
            except Exception:
                outcome(best, "writer_conflict", proof)
                raise
            existing = None if written else db.get_virtual_item_by_episode(imdb_id, season, episode)
            existing_matches = bool(existing and existing.get("info_hash") == best.info_hash)
            if existing_matches and proof is not None:
                try:
                    existing_matches = episode_selection.validate_proof(existing.get("episode_file_proof")) == proof
                except (ValueError, TypeError):
                    existing_matches = False
            if written or existing_matches:
                outcome(best, "selected", proof)
                search_engine.mark_selected(ckey, best, "torbox", run_id=run_id)
                db.mark_episode_status(imdb_id, season, episode, "found")
                log.info("Monitor: lazy strm created for %s S%02dE%02d", title, season, episode)
                return True
            outcome(best, "writer_conflict", proof)
            return False

        nzbs = _safe_episode_nzbs(
            candidates,
            expected_title=expected_title,
            require_title=require_title,
            label=f"{title} S{season:02d}E{episode:02d}",
        )
        for item in candidates:
            if item.is_usenet:
                outcome(item, "eligible" if item in nzbs else "nzb_unusable")
        if nzbs:
            best_nzb = nzbs[0]
            try:
                result = torbox.add_nzb(
                    best_nzb.nzb_url, name=best_nzb.title,
                    reason="series-monitor-lazy-nzb")
                import strm_generator
                written = strm_generator.create_lazy_episode_strm(
                    info_hash=best_nzb.info_hash,
                    magnet=best_nzb.nzb_url,
                    title=title,
                    season=season,
                    episode=episode,
                    imdb_id=imdb_id,
                    quality=best_nzb.quality,
                    source=best_nzb.source,
                    size_gb=best_nzb.size_gb,
                    protocol="usenet",
                    nzb_url=best_nzb.nzb_url,
                    usenet_id=(result or {}).get("id"),
                )
                existing = None if written else db.get_virtual_item_by_episode(imdb_id, season, episode)
                if written or (existing and existing.get("info_hash") == best_nzb.info_hash):
                    outcome(best_nzb, "selected")
                    search_engine.mark_selected(ckey, best_nzb, "torbox-usenet", run_id=run_id)
                    db.mark_episode_status(imdb_id, season, episode, "found")
                    log.info("Monitor: lazy NZB strm created for %s S%02dE%02d",
                             title, season, episode)
                    return True
                outcome(best_nzb, "writer_conflict")
            except torbox.RateLimited:
                raise processor.RateLimited()
            except Exception as exc:
                outcome(best_nzb, "provider_error")
                log.warning("Monitor: NZB fallback failed for %s S%02dE%02d: %s",
                            title, season, episode, exc)

        log.info("Monitor: no cached torrent or usable NZB for %s S%02dE%02d",
                 title, season, episode)
        return False

    if not candidates:
        log.info("Monitor: no acceptable candidates for %s S%02dE%02d (still wanted)",
                 title, season, episode)
        return False

    # check_cached is torrent-only; usenet candidates always look "uncached"
    # so they get prioritised after cached torrents. That's the desired order:
    # cached torrent (instant) > NZB (downloaded fresh, usually fast) > uncached torrent.
    torrent_hashes = [s.info_hash for s in candidates if not s.is_usenet]
    cached_hashes = search_engine.cache_map(ckey, candidates).get("torbox", set()) \
        if torrent_hashes else set()
    cached_before_sanity = [
        s for s in candidates if not s.is_usenet and s.info_hash in cached_hashes
    ]
    # Drop any cached torrent whose real TorBox files aren't this episode (e.g. a
    # full-season/complete-series pack with no identifiable SxxEyy file), so we
    # don't add a hash that can never materialise this episode.
    import release_sanity
    cached_torrents = release_sanity.filter_cached(
        cached_before_sanity, kind="episode", season=season, episode=episode,
        imdb_id=imdb_id, label=f"{title} S{season:02d}E{episode:02d}")
    expected_title = str(search_override.get("episode_title") or "")
    require_title = _episode_requires_title_verification(
        candidates,
        expected_title,
        len(cached_torrents) < len(cached_before_sanity),
    )
    nzbs = _safe_episode_nzbs(
        candidates,
        expected_title=expected_title,
        require_title=require_title,
        label=f"{title} S{season:02d}E{episode:02d}",
    )
    uncached_torrents = [s for s in candidates if not s.is_usenet and s.info_hash not in cached_hashes]
    uncached_torrents = _episode_title_verified_candidates(
        uncached_torrents, expected_title, require_title
    )
    for item in candidates:
        if item.is_usenet:
            outcome(item, "eligible" if item in nzbs else "nzb_unusable")
        elif item.info_hash not in cached_hashes:
            outcome(item, "notcached" if item in uncached_torrents else "title_refusal")
        else:
            outcome(item, "eligible" if item in cached_torrents else "file_refusal")
    ordered = cached_torrents + nzbs + uncached_torrents
    if not ordered:
        log.info("Monitor: no identity-verifiable candidates for %s S%02dE%02d",
                 title, season, episode)
        return False
    for stream in ordered:
        if stream.is_usenet:
            if not stream.nzb_url:
                continue
            try:
                torbox.add_nzb(stream.nzb_url, name=stream.title, reason="series-monitor-nzb")
                outcome(stream, "selected")
                search_engine.mark_selected(ckey, stream, "torbox-usenet", run_id=run_id)
                log.info("Monitor: added NZB %s S%02dE%02d (%s)",
                         title, season, episode, stream.source)
                return True
            except torbox.RateLimited:
                outcome(stream, "provider_error")
                raise processor.RateLimited()
            except Exception as exc:
                outcome(stream, "provider_error")
                if "429" in str(exc):
                    raise processor.RateLimited()
                log.warning("Monitor: NZB add failed %s S%02dE%02d: %s",
                            title, season, episode, exc)
                continue

        # Skip createtorrent if already in the TorBox library.
        existing = torbox.find_by_hash(stream.info_hash)
        if existing and torbox._is_ready(existing):
            outcome(stream, "selected")
            search_engine.mark_selected(ckey, stream, "torbox", run_id=run_id)
            log.info("Monitor: %s S%02dE%02d already in TorBox library", title, season, episode)
            return True
        try:
            torbox.add_magnet(stream.magnet, reason="series-monitor")
            added_item = torbox.wait_until_ready(stream.info_hash)
            if not added_item or not torbox._is_ready(added_item):
                log.info("Monitor: %s S%02dE%02d still downloading  -  strm will follow once ready",
                         title, season, episode)
                return False
            log.info("Monitor: added %s S%02dE%02d", title, season, episode)
            outcome(stream, "selected")
            search_engine.mark_selected(ckey, stream, "torbox", run_id=run_id)
            return True
        except torbox.RateLimited:
            outcome(stream, "provider_error")
            raise processor.RateLimited()
        except Exception as exc:
            outcome(stream, "provider_error")
            if processor._is_429(exc):
                raise processor.RateLimited()
            log.warning("Monitor: failed to add %s S%02dE%02d: %s", title, season, episode, exc)

    # TorBox couldn't serve it  -  try RealDebrid (no createtorrent limit).
    rd_winner = processor._try_realdebrid_fallback(
        title, candidates, media_type="episode", season=season, episode=episode,
    )
    if rd_winner:
        log.info("Monitor: served %s S%02dE%02d via RealDebrid", title, season, episode)
        return True
    return False


def search_episode_now(imdb_id: str, title: str, season: int, episode: int) -> bool:
    """Manual trigger: search a single episode immediately."""
    ep_rows = [e for e in db.get_all_wanted_episodes()
               if e["imdb_id"] == imdb_id and e["season"] == season and e["episode"] == episode]
    if ep_rows:
        _retry_episode(ep_rows[0])
    else:
        fake = {"id": 0, "imdb_id": imdb_id, "title": title,
                "season": season, "episode": episode, "attempt_count": 0}
        _retry_episode(fake)
    return strm_exists_episode(title, season, episode, imdb_id=imdb_id)


def _search_and_add_season(imdb_id: str, title: str, seasons: list[int]) -> None:
    for season in seasons:
        streams: list = []
        seen_pack: set = set()
        if _settings.get("ZILEAN_ENABLED", False):
            for s in zilean.fetch_streams(imdb_id, season=season, episode=1):
                if s.info_hash not in seen_pack:
                    seen_pack.add(s.info_hash); streams.append(s)
        for s in torrentio.fetch_streams("series", imdb_id, season=season, episode=1):
            if s.info_hash not in seen_pack:
                seen_pack.add(s.info_hash); streams.append(s)
        import mediafusion as _mf
        import prowlarr as _pa
        for s in _mf.fetch_streams("series", imdb_id, season=season, episode=1):
            if s.info_hash not in seen_pack:
                seen_pack.add(s.info_hash); streams.append(s)
        for s in _pa.fetch_streams(
                "series", imdb_id, season=season, episode=1, title=title):
            if s.info_hash not in seen_pack:
                seen_pack.add(s.info_hash); streams.append(s)
        candidates = torrentio.rank_streams(streams, prefer_season_pack=True)
        if not candidates:
            continue
        cached_hashes = torbox.check_cached([s.info_hash for s in candidates])
        ordered = [s for s in candidates if s.info_hash in cached_hashes] or candidates[:1]
        for stream in ordered:
            try:
                torbox.add_magnet(stream.magnet, reason="seerr-sync")
                torbox.wait_until_ready(stream.info_hash)
                log.info("Monitor: added new season %s S%02d", title, season)
                break
            except Exception as exc:
                log.warning("Monitor: failed adding %s S%02d: %s", title, season, exc)


# ── Movie sync ────────────────────────────────────────────────────────────────

def sync_movies() -> None:
    """Sync approved movie requests from Seerr and check filesystem.
    No-op when SEERR_URL is empty (SPA-only mode)."""
    if not seerr.is_configured():
        return
    log.info("Monitor: syncing movie requests from Seerr")
    try:
        items = seerr.list_approved_requests(take=100)
    except Exception as exc:
        log.error("Monitor: failed to fetch Seerr requests: %s", exc)
        return

    for item in items:
        media = item.get("media") or {}
        raw_type = (media.get("mediaType") or media.get("media_type") or "").lower()
        if raw_type != "movie":
            continue

        title = media.get("title") or media.get("originalTitle") or ""
        imdb_id = media.get("imdbId") or media.get("imdb_id")
        if not imdb_id:
            tmdb_id_val = media.get("tmdbId")
            if tmdb_id_val:
                imdb_id = tmdb.tmdb_to_imdb(tmdb_id_val, media_type="movie")
        if not imdb_id or not title:
            continue

        requested_by = (item.get("requestedBy") or {}).get("displayName") or None
        requested_at = item.get("createdAt") or None

        db.upsert_media_item(imdb_id, title, "movie",
                              seerr_request_id=item.get("id"),
                              requested_by=requested_by,
                              requested_at=requested_at)

        found = strm_exists_movie(title)
        status = "available" if found else "pending"
        db.update_media_item_status(imdb_id, "movie", status, strm_found=found)

    log.info("Monitor: movie sync complete")


def sync_series() -> None:
    """Sync approved TV requests from Seerr into monitored_series.
    No-op when SEERR_URL is empty (SPA-only mode)."""
    if not seerr.is_configured():
        return
    log.info("Monitor: syncing series requests from Seerr")
    try:
        items = seerr.list_approved_requests(take=100)
    except Exception as exc:
        log.error("Monitor: failed to fetch Seerr requests: %s", exc)
        return

    added = 0
    for item in items:
        media = item.get("media") or {}
        raw_type = (media.get("mediaType") or media.get("media_type") or "").lower()
        if raw_type not in ("tv", "series"):
            continue

        title = media.get("title") or media.get("originalTitle") or media.get("name") or ""
        imdb_id = media.get("imdbId") or media.get("imdb_id")
        if not imdb_id:
            tmdb_id_val = media.get("tmdbId")
            if tmdb_id_val:
                imdb_id = tmdb.tmdb_to_imdb(tmdb_id_val, media_type="tv")
        if not imdb_id or not title:
            continue

        seasons_raw = item.get("seasons") or []
        seasons = sorted({s.get("seasonNumber") for s in seasons_raw if s.get("seasonNumber")})

        add_series(imdb_id, title, seasons)
        added += 1

    log.info("Monitor: series sync complete (%d series)", added)
