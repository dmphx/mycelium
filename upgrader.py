"""Quality auto-upgrade and season-pack consolidation.

run_auto_upgrade(): walks current successful requests, fetches fresh
candidates, and if a strictly better cached release exists, swaps it in.

run_pack_consolidation(): for series with N per-episode torrents of the
same season, looks for a cached season pack and atomically replaces them.
"""
import logging
import os
import threading
import time
from collections import Counter, defaultdict
from functools import wraps
from pathlib import Path

import db
import jellyfin
import locks
import media_servers
import playback_guard
import settings as _settings
import strm_generator
import torbox
import torrentio
import zilean
from config import MEDIA_PATH
from webhook_parser import MediaRequest

log = logging.getLogger(__name__)


_QUALITY_RANK = {"2160p": 4, "1080p": 3, "720p": 2, "480p": 1, "?": 0}
_auto_upgrade_lock = threading.Lock()
_pack_consolidation_lock = threading.Lock()


def _single_run(lock):
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            if not lock.acquire(blocking=False):
                log.info("%s already running", fn.__name__)
                return 0
            try:
                return fn(*args, **kwargs)
            finally:
                lock.release()
        return run
    return decorate


def _quality_score(q: str | None) -> int:
    return _QUALITY_RANK.get((q or "?").lower(), 0)


def _movie_runtime_override(imdb_id: str) -> dict:
    import tmdb
    try:
        sec = tmdb.get_movie_runtime_sec(imdb_id)
        identity = tmdb.title_identity(imdb_id, "movie") or {}
        return {"runtime_minutes": sec / 60.0 if sec else None,
                "original_language": identity.get("original_language"),
                "movie_title": identity.get("title") or None}
    except Exception:
        return {}


def _episode_runtime_override(imdb_id: str, season: int, episode: int = 1) -> dict:
    import tmdb
    try:
        sec = tmdb.get_episode_runtime_sec(imdb_id, season, episode)
        return {"runtime_minutes": sec / 60.0 if sec else None}
    except Exception:
        return {}


def _fetch_movie_candidates(imdb_id: str) -> list:
    override = _movie_runtime_override(imdb_id)
    if _settings.get("ZILEAN_ENABLED", False):
        streams = zilean.fetch_streams(imdb_id)
        candidates = torrentio.rank_streams(streams, override=override)
        if candidates:
            return candidates
    streams = torrentio.fetch_streams("movie", imdb_id)
    return torrentio.rank_streams(streams, override=override)


def _fetch_season_candidates(imdb_id: str, season: int) -> list:
    import release_sanity
    override = _episode_runtime_override(imdb_id, season)
    identity = release_sanity.series_identity(imdb_id)
    if identity is not None:
        override["show_identity"] = identity
    if _settings.get("ZILEAN_ENABLED", False):
        streams = zilean.fetch_streams(imdb_id, season=season, episode=1)
        candidates = torrentio.rank_streams(streams, prefer_season_pack=True, override=override)
        if candidates:
            return candidates
    streams = torrentio.fetch_streams("series", imdb_id, season=season, episode=1)
    return torrentio.rank_streams(streams, prefer_season_pack=True, override=override)


def _better_cached(candidates: list, current_quality: str, current_hash: str) -> object | None:
    """Return the best cached candidate strictly better than current_quality."""
    if not candidates:
        return None
    cached = torbox.check_cached([c.info_hash for c in candidates[:20]])
    current_score = _quality_score(current_quality)
    for c in candidates:
        if c.info_hash not in cached:
            continue
        if c.info_hash.lower() == (current_hash or "").lower():
            continue
        if _quality_score(c.quality) > current_score:
            return c
    return None


def _run_auto_upgrade_catbox() -> int:
    """Catbox variant: scan virtual_items for better cached releases.
    Upgrade = swap magnet/hash/quality in DB only; .strm stays identical."""
    import catbox
    import debrid
    upgraded = 0
    items = db.get_upgradeable_virtual_items()
    log.info("Auto-upgrade (catbox): checking %d upgradeable virtual item(s)", len(items))
    for item in items:
        if playback_guard.defer("auto_upgrade"):
            break
        try:
            candidates = _fetch_movie_candidates(item["imdb_id"])
            if not candidates:
                continue
            hashes = [c.info_hash for c in candidates[:20]]
            cached = debrid.check_cached_multi(hashes).get("torbox", set())
            current_score = _quality_score(item.get("quality"))
            better = next(
                (c for c in candidates
                 if c.info_hash in cached
                 and c.info_hash.lower() != (item.get("info_hash") or "").lower()
                 and _quality_score(c.quality) > current_score),
                None,
            )
            if not better:
                continue
            log.info("Catbox upgrade: %s  %s → %s", item["title"], item.get("quality"), better.quality)
            source = better.name.split()[0] if better.name else None
            db.update_virtual_item_upgrade(item["token"], better.info_hash, better.magnet,
                                            better.quality, source)
            catbox.invalidate_url_cache(item["token"])
            db.log_activity("upgraded", item["title"],
                            f"{item.get('quality')} → {better.quality}", True)
            upgraded += 1
        except Exception as exc:
            log.warning("Catbox upgrade failed for %s: %s", item.get("title"), exc)
    if upgraded:
        log.info("Auto-upgrade (catbox): %d title(s) upgraded", upgraded)
    return upgraded


@_single_run(_auto_upgrade_lock)
def run_auto_upgrade() -> int:
    """Scan recent successful requests for better cached releases."""
    if playback_guard.defer("auto_upgrade"):
        return 0
    if not _settings.get("AUTO_UPGRADE_ENABLED", True):
        return 0
    if _settings.get("CATBOX_MODE", False):
        return _run_auto_upgrade_catbox()
    log.info("Auto-upgrade: scanning")
    upgraded = 0
    successes = [r for r in db.get_recent(500) if r["status"] == "success" and r.get("info_hash")]
    for row in successes:
        if playback_guard.defer("auto_upgrade"):
            break
        if row["media_type"] != "movie":
            continue
        if _quality_score(row.get("quality")) >= _QUALITY_RANK["2160p"]:
            continue
        try:
            candidates = _fetch_movie_candidates(row["imdb_id"])
            better = _better_cached(candidates, row.get("quality") or "?", row["info_hash"] or "")
            if not better:
                continue
            log.info("Upgrade candidate for %s: %s → %s", row["title"], row.get("quality"), better.quality)
            torbox.add_magnet(better.magnet, reason="upgrade")
            item = torbox.wait_until_ready(better.info_hash)
            if not item:
                continue
            strm_generator.create_strm_for_torrent(item["id"], row["title"], "movie")
            db.update_request(row["id"], "success", quality=better.quality,
                              source=better.name.split()[0], info_hash=better.info_hash)
            db.log_activity("upgraded", row["title"],
                            f"{row.get('quality')} → {better.quality}", True)
            strm_generator._cache_cdn_url(better.info_hash, item, row["title"])
            upgraded += 1
        except torbox.RateLimited as exc:
            log.info("Auto-upgrade: stopping early, %s", exc)
            break
        except Exception as exc:
            log.warning("Upgrade failed for %s: %s", row["title"], exc)
    if upgraded:
        jellyfin.refresh_library()
        log.info("Auto-upgrade: %d title(s) upgraded", upgraded)
    return upgraded


def _group_episode_strms_by_season() -> dict[tuple[str, int], list[Path]]:
    """Walk MEDIA_PATH/series and group strm files by (title, season)."""
    media = Path(MEDIA_PATH) / "series"
    if not media.is_dir():
        return {}
    groups: dict[tuple[str, int], list[Path]] = defaultdict(list)
    for show_dir in media.iterdir():
        if not show_dir.is_dir():
            continue
        for season_dir in show_dir.iterdir():
            if not season_dir.is_dir():
                continue
            try:
                season = int("".join(c for c in season_dir.name if c.isdigit()))
            except ValueError:
                continue
            strms = list(season_dir.glob("*.strm"))
            if strms:
                groups[(show_dir.name, season)] = strms
    return groups


def _folder_imdb_votes() -> dict[str, Counter]:
    """Series folder name -> Counter of the imdb ids its virtual items carry."""
    root = Path(MEDIA_PATH) / "series"
    votes: dict[str, Counter] = defaultdict(Counter)
    for imdb_id, strm_path in db.get_series_strm_paths():
        try:
            parts = Path(strm_path).relative_to(root).parts
        except ValueError:
            continue
        if len(parts) >= 2:
            votes[parts[0]][imdb_id] += 1
    return votes


def _resolve_series_folder(folder: str, votes: dict[str, Counter],
                           by_title: dict[str, set[str]],
                           monitored_ids: set[str]) -> str | None:
    """IMDb id of the monitored show a series folder holds, or None if unsure.

    Folder names are not identities: "The Traitors" (US) and "The Traitors
    (2022)" (UK) are both monitored under the title "The Traitors". The
    folder's tvshow.nfo and the imdb ids of the virtual items stored in it
    decide; a monitored title is only trusted when no other show shares it.
    """
    nfo_imdb = strm_generator._series_folder_imdb(Path(MEDIA_PATH) / "series" / folder)
    vote_imdb = None
    counts = votes.get(folder)
    if counts:
        top, top_count = counts.most_common(1)[0]
        if top_count * 2 > sum(counts.values()):
            vote_imdb = top
    if nfo_imdb and vote_imdb and nfo_imdb != vote_imdb:
        log.warning("Pack consolidation: %s tvshow.nfo says %s but its items say %s  -  skipping",
                    folder, nfo_imdb, vote_imdb)
        return None
    imdb_id = nfo_imdb or vote_imdb
    if imdb_id:
        return imdb_id if imdb_id in monitored_ids else None
    titled = by_title.get(folder) or set()
    if len(titled) > 1:
        log.info("Pack consolidation: %s matches %d monitored shows by title and has no "
                 "nfo/item identity  -  skipping", folder, len(titled))
        return None
    return next(iter(titled), None)


@_single_run(_pack_consolidation_lock)
def run_pack_consolidation() -> int:
    """For each series-season with >=3 per-episode strms, try to swap in a cached pack."""
    if playback_guard.defer("pack_consolidation"):
        return 0
    if not _settings.get("SEASON_PACK_CONSOLIDATION_ENABLED", True):
        return 0
    if _settings.get("CATBOX_MODE", False):
        # Catbox .strm files are proxy tokens, not TorBox file URLs. A pack
        # whose parsed title matches the folder hits existing paths and writes
        # nothing (on 2026-09-17/18: 101 pack adds, 96 wrote 0, 0 consolidated,
        # each run exhausting the background createtorrent budget). One whose
        # title differs writes a second folder and then deletes the original
        # .strm files, orphaning their virtual items.
        log.info("Season-pack consolidation: skipped in catbox mode (lazy .strm "
                 "tokens cannot be swapped for a pack)")
        return 0
    log.info("Season-pack consolidation: scanning")
    groups = _group_episode_strms_by_season()
    consolidated = 0
    by_title: dict[str, set[str]] = defaultdict(set)
    for series in db.get_all_monitored_series():
        by_title[series["title"]].add(series["imdb_id"])
    monitored_ids = set().union(*by_title.values())
    votes = _folder_imdb_votes()
    folder_imdb: dict[str, str | None] = {}
    for (title, season), strms in groups.items():
        if playback_guard.defer("pack_consolidation"):
            break
        if len(strms) < 3:
            continue
        if title not in folder_imdb:
            folder_imdb[title] = _resolve_series_folder(title, votes, by_title, monitored_ids)
        imdb_id = folder_imdb[title]
        if not imdb_id:
            continue
        try:
            candidates = _fetch_season_candidates(imdb_id, season)
            packs = [c for c in candidates if getattr(c, "is_season_pack", False)]
            if not packs:
                continue
            cached = torbox.check_cached([p.info_hash for p in packs[:10]])
            pack = next((p for p in packs if p.info_hash in cached), None)
            if not pack:
                continue
            log.info("Pack candidate for %s S%02d: %s (%d strms → 1 pack)",
                     title, season, pack.quality, len(strms))
            torbox.add_magnet(pack.magnet, reason="upgrade-pack")
            item = torbox.wait_until_ready(pack.info_hash)
            if not item:
                continue
            # Write pack strms first; only remove old files if new ones were created.
            new_count = strm_generator.process_torrent(item)
            if not new_count:
                log.warning("Pack consolidation: process_torrent wrote 0 strms for %s S%02d — keeping old strms",
                            title, season)
                continue
            for s in strms:
                try:
                    s.unlink()
                    media_servers.mark_deleted(s)
                except Exception:
                    pass
            db.log_activity("consolidated", f"{title} S{season:02d}",
                            f"{len(strms)} episodes → 1 pack ({pack.quality})", True)
            consolidated += 1
        except torbox.RateLimited as exc:
            log.info("Season-pack consolidation: stopping early, %s", exc)
            break
        except Exception as exc:
            log.warning("Pack consolidation failed for %s S%02d: %s", title, season, exc)
    if consolidated:
        jellyfin.refresh_library()
        log.info("Season-pack consolidation: %d season(s) consolidated", consolidated)
    return consolidated


def _wanted_movie_is_pending(imdb_id: str) -> bool:
    with db._connect() as conn:
        return conn.execute("SELECT 1 FROM wanted_movies WHERE imdb_id=?", (imdb_id,)).fetchone() is not None


def recheck_wanted() -> int:
    """Re-search every wanted movie; add it the moment an acceptable-quality
    release becomes available. Quota-aware: stops once the TorBox createtorrent
    budget is low (RealDebrid fallback inside processor still applies)."""
    import processor
    if playback_guard.defer("wanted_recheck"):
        return 0
    batch = max(1, int(os.environ.get("WANTED_MOVIE_BATCH", "50") or "50"))
    delay = max(0.0, float(os.environ.get("WANTED_MOVIE_DELAY_SEC", "2") or "2"))
    wanted = db.get_wanted_movies(limit=batch)
    if not wanted:
        return 0
    log.info("Wanted: rechecking %d movie(s) for an acceptable release", len(wanted))
    added = 0
    for w in wanted:
        if playback_guard.defer("wanted_recheck"):
            break
        import indexer_backoff
        cooldown = indexer_backoff.remaining()
        if cooldown > 0:
            log.info("Wanted: scraper pool in 429 backoff, sleeping %.0fs", cooldown)
            time.sleep(cooldown)
        usage = torbox.createtorrent_usage()
        if usage["count"] >= torbox._CREATETORRENT_LIMIT_HOUR - 2:
            log.info("Wanted: createtorrent budget low (%d/%d)  -  pausing recheck",
                     usage["count"], torbox._CREATETORRENT_LIMIT_HOUR)
            break
        req = MediaRequest(title=w["title"], media_type="movie",
                            imdb_id=w["imdb_id"], seasons=[])
        with locks.imdb_mutex(w["imdb_id"], blocking=False) as acquired:
            if not acquired:
                continue
            if not _wanted_movie_is_pending(w["imdb_id"]):
                continue
            try:
                ok, winner = processor._process_movie(req)
            except processor.RateLimited:
                log.info("Wanted: rate limited  -  pausing recheck")
                break
            except Exception as exc:
                log.warning("Wanted recheck failed for %s: %s", w["title"], exc)
                db.touch_wanted_movie(w["imdb_id"])
                continue
            if ok:
                db.remove_wanted_movie(w["imdb_id"])
                processor._WANTED.pop(w["imdb_id"], None)
                db.log_activity("found", w["title"],
                                f"acceptable release found ({winner.quality if winner else '?'})", True)
                log.info("Wanted: %s is now available  -  added", w["title"])
                added += 1
            else:
                # Still nothing acceptable; clear the transient wanted flag set by
                # _process_movie so it doesn't leak, and bump the attempt counter.
                processor._WANTED.pop(w["imdb_id"], None)
                db.touch_wanted_movie(w["imdb_id"])
        if delay > 0:
            time.sleep(delay)
    if added:
        jellyfin.refresh_library()
        log.info("Wanted: %d movie(s) became available and were added", added)
    return added
