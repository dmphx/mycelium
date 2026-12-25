"""Keep the titles people are likely to play next ready in TorBox.

A title that is not in the TorBox account has no real file behind it, so a
player that opens the file directly gets nothing. This job keeps a short list
ready: titles somebody started and did not finish, and the next episode of what
somebody watched.

Rules, all enforced here:
- off unless KEEP_READY_ENABLED is set; turned off, the Catbox clean-up releases
  the titles again
- at most MAX_TITLES titles, at most MAX_CALLS_PER_HOUR add calls an hour whatever
  their answer, a title at most once in RETRY_HOURS
- only the release the title already has, and only when TorBox holds it: nothing
  is searched, nothing is downloaded
- deletes nothing, and never claims a torrent that was in the account already;
  what this job added counts towards the limit until TorBox says it is gone
- an answer it does not understand means "add nothing"
- the table and the logs hold tokens and counts, no titles
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from typing import NamedTuple

import blacklist
import catbox
import config
import db
import enrichment
import playback_guard
import settings
import torbox

log = logging.getLogger(__name__)

REASON = "keep-ready"
MAX_TITLES = 200
MAX_CALLS_PER_HOUR = 10
MAX_CALLS_PER_RUN = 5
WINDOW_DAYS = 120
RETRY_HOURS = 24
# This many failed calls within RETRY_HOURS stop all calls for that long.
MAX_ERRORS = 2
INTERVAL_MINUTES = 30

_HISTORY_PAGE = 200
_HISTORY_MAX_PAGES = 25
_MAX_LOOKUPS = 400
# Plex counts a title as watched near its end; the session goes on for a while.
_FINISH_MARGIN_SEC = 3600
_HASH = re.compile(r"[0-9a-f]{40}")
_run_lock = threading.Lock()


class Wish(NamedTuple):
    token: str
    info_hash: str
    reason: str  # "started" or "next"


class _SourceError(Exception):
    """A source did not answer completely, so the list cannot be trusted."""


class _Stop(Exception):
    """End the adds of this run."""


def enabled() -> bool:
    return bool(settings.get("KEEP_READY_ENABLED", config.KEEP_READY_ENABLED))


# ── the list ─────────────────────────────────────────────────────────────────

def _plex_xml(path: str, missing_ok: bool = False, **params) -> ET.Element | None:
    response = enrichment._plex_request("GET", path, params=params, timeout=15)
    if missing_ok and response.status_code == 404:
        return None
    if response.status_code != 200:
        raise _SourceError(f"Plex answered {response.status_code}")
    root = ET.fromstring(response.content)
    if root.tag != "MediaContainer":
        raise _SourceError("unexpected Plex answer")
    return root


def _number(raw: str | None) -> int:
    try:
        return int(raw or 0)
    except ValueError:
        return 0


def _history(cutoff: int) -> list[dict]:
    """Finished views of all accounts since cutoff, newest first."""
    rows: list[dict] = []
    for page in range(_HISTORY_MAX_PAGES):
        root = _plex_xml("/status/sessions/history/all", **{
            "sort": "viewedAt:desc",
            "X-Plex-Container-Start": page * _HISTORY_PAGE,
            "X-Plex-Container-Size": _HISTORY_PAGE,
        })
        for node in root:
            if _number(node.get("viewedAt")) < cutoff:
                return rows
            rows.append(dict(node.attrib))
        if len(root) < _HISTORY_PAGE:
            return rows
    # Newest first, so a cut here only loses the oldest views.
    return rows


def _item_for(paths: list[str]) -> dict | None:
    for path in paths:
        library = enrichment._library_part_path(path)
        item = db.find_virtual_item_by_plex_path(library) if library else None
        if item:
            return item
    return None


def _parts(node: ET.Element) -> list[str]:
    return [part.get("file") for part in node.iter("Part") if part.get("file")]


def _next_episode(item: dict) -> dict | None:
    imdb_id, season, episode = item.get("imdb_id"), item.get("season"), item.get("episode")
    if not imdb_id or season is None or episode is None:
        return None
    return (db.get_virtual_item_by_episode(imdb_id, season, episode + 1)
            or db.get_virtual_item_by_episode(imdb_id, season + 1, 1))


def build_list(now: float | None = None) -> tuple[list[Wish], Counter]:
    """Return the titles to keep ready, best first, and a count of the ones
    that could not be used. Raises when a source fails: half a list would
    release titles that still belong on it."""
    now = time.time() if now is None else now
    cutoff = int(now) - WINDOW_DAYS * 86400
    refused: Counter = Counter()

    history = _history(cutoff)
    finished_at: dict[str, int] = {}
    newest_views: dict[tuple, dict] = {}
    for view in history:
        key, viewed = view.get("ratingKey") or "", _number(view.get("viewedAt"))
        finished_at[key] = max(viewed, finished_at.get(key, 0))
        if view.get("type") == "episode" and key:
            # The newest view per person and show; the rows are newest first.
            show = view.get("grandparentKey") or view.get("grandparentTitle") or key
            newest_views.setdefault((view.get("accountID"), show), view)

    started: dict[str, tuple[int, dict]] = {}
    watched: list[tuple[int, dict]] = []

    for event in db.get_started_plex_items(cutoff):
        item = db.get_virtual_item(event["token"])
        if not item:
            refused["unknown"] += 1
            continue
        if finished_at.get(event["rating_key"], 0) >= event["seen_at"] - _FINISH_MARGIN_SEC:
            watched.append((event["seen_at"], item))
        elif event["seen_at"] > started.get(item["token"], (0,))[0]:
            started[item["token"]] = (event["seen_at"], item)

    # On Deck only knows the owner of the Plex token.
    on_deck = _plex_xml("/library/onDeck", **{
        "X-Plex-Container-Start": 0, "X-Plex-Container-Size": MAX_TITLES})
    for node in on_deck:
        seen = _number(node.get("lastViewedAt"))
        if _number(node.get("viewOffset")) <= 0 or seen < cutoff:
            continue
        item = _item_for(_parts(node))
        if not item:
            refused["unknown"] += 1
        elif seen > started.get(item["token"], (0,))[0]:
            started[item["token"]] = (seen, item)

    for view in list(newest_views.values())[:_MAX_LOOKUPS]:
        root = _plex_xml(f"/library/metadata/{_number(view['ratingKey'])}", missing_ok=True)
        item = _item_for(_parts(root)) if root is not None else None
        if item:
            watched.append((_number(view.get("viewedAt")), item))
        else:
            refused["unknown"] += 1

    wishes: dict[str, Wish] = {}

    def wish(item: dict, reason: str) -> None:
        token = item["token"]
        if token in wishes:
            return
        if len(wishes) >= MAX_TITLES:
            refused["list_full"] += 1
            return
        wishes[token] = Wish(token, (item.get("info_hash") or "").lower(), reason)

    for _, item in sorted(started.values(), key=lambda pair: -pair[0]):
        wish(item, "started")
    # Whoever is halfway through an episode wants the one after it as well.
    for _, item in sorted([*watched, *started.values()], key=lambda pair: -pair[0]):
        if item.get("media_type") != "series":
            continue
        following = _next_episode(item)
        if following:
            wish(following, "next")
        else:
            refused["no_next_episode"] += 1
    return list(wishes.values()), refused


# ── the adds ─────────────────────────────────────────────────────────────────

class _Account(NamedTuple):
    ready: dict[str, bool]  # hash -> ready to stream
    ids: set[int]
    size_gb: float


def _read_account() -> _Account:
    """Everything in the TorBox account, whoever added it."""
    ready: dict[str, bool] = {}
    ids: set[int] = set()
    size = 0
    pages = int(os.environ.get("SPORE_MYLIST_MAX_PAGES", "500") or "500")
    for torrent in torbox.iter_torrents(max_pages=pages, complete=True):
        info_hash = (torrent.get("hash") or "").lower()
        ready[info_hash] = ready.get(info_hash, False) or bool(torbox._is_ready(torrent))
        ids.add(torrent.get("id"))
        size += int(torrent.get("size") or 0)
    if not ids:
        # Mycelium's own titles live here; an empty list is not credible.
        raise _SourceError("TorBox returned an empty account")
    return _Account(ready, ids, size / 1024 ** 3)


def _refusal(item: dict | None, wish: Wish) -> str | None:
    """Why this title is not added, or None."""
    if not item or (item.get("info_hash") or "").lower() != wish.info_hash:
        return "changed"
    if ((item.get("protocol") or "torrent").lower() != "torrent"
            or (item.get("debrid_provider") or "torbox").lower() != "torbox"):
        return "not_a_torbox_torrent"
    if not _HASH.fullmatch(wish.info_hash):
        return "no_hash"
    if blacklist.is_blacklisted(wish.info_hash):
        return "blacklisted"
    return None


def _held(account: _Account) -> int:
    """How many torrents this job added are still in the account."""
    held = 0
    for torbox_id in db.get_keep_ready_torrents():
        if torbox_id not in account.ids and torbox.torrent_is_gone(torbox_id):
            db.forget_keep_ready_torrent(torbox_id)
        else:
            held += 1
    return held


def _add(wish: Wish, account: _Account, stale_id: int | None) -> str:
    """Make one add call and claim the torrent. Returns "added" or a refusal
    reason; raises _Stop when the account should be left alone."""
    call = db.start_keep_ready_call(wish.token)
    try:
        added = torbox.add_magnet(
            f"magnet:?xt=urn:btih:{wish.info_hash}", reason=REASON, only_cached=True)
    except torbox.RateLimited:
        db.finish_keep_ready_call(call, "rate_limited")
        raise _Stop("rate_limited") from None
    except torbox.AddRefused as exc:
        if exc.code == "DUPLICATE_ITEM":
            # Somebody added it since the listing. It stays theirs.
            db.finish_keep_ready_call(call, "already_present")
            return "already_present"
        if exc.code == "DOWNLOAD_NOT_CACHED":
            db.finish_keep_ready_call(call, "not_held_by_torbox")
            return "not_held_by_torbox"
        db.finish_keep_ready_call(call, "error")
        raise _Stop(f"refused_{exc.code or 'unknown'}".lower()) from None
    except Exception as exc:
        db.finish_keep_ready_call(call, "error")
        raise _Stop(f"failed_{type(exc).__name__}".lower()) from None
    torbox_id = added.get("id") or added.get("torrent_id")
    if not isinstance(torbox_id, int):
        db.finish_keep_ready_call(call, "error")
        raise _Stop("no_id_in_answer")
    if torbox_id in account.ids:
        # TorBox handed out a torrent that was there before this run.
        db.finish_keep_ready_call(call, "already_present")
        return "already_present"
    db.finish_keep_ready_call(call, "added", torbox_id)
    if db.claim_virtual_torbox_id(wish.token, wish.info_hash, torbox_id, stale_id):
        return "added"
    # The title moved on while TorBox answered, and its new torrent has no owner.
    # It counts towards the limit. Deleting it could take it from somebody who
    # found it in the meantime.
    return "changed"


def _add_locked(wish: Wish, account: _Account) -> str:
    """Check the title once more under its release lock, then add it. A player
    on the same title waits for the same lock."""
    with catbox._token_lock(wish.token):
        item = db.get_virtual_item(wish.token)
        reason = _refusal(item, wish)
        if reason:
            return reason
        known = item.get("torbox_id")
        if known is not None and (known in account.ids or not torbox.torrent_is_gone(known)):
            return "changed"
        return _add(wish, account, stale_id=known)


def _fill(wishes: list[Wish], refused: Counter) -> dict:
    """Add what is missing, within the limits."""
    account = _read_account()
    held = _held(account)
    result = {"ready": 0, "waiting": 0, "added": 0, "held": held, "stopped": ""}
    calls = db.get_keep_ready_calls(RETRY_HOURS)
    # A rate limit says nothing about the title itself.
    tried = {call["token"] for call in calls if call["result"] != "rate_limited"}
    missing: list[Wish] = []
    seen: set[str] = set()
    for wish in wishes:
        if wish.info_hash in account.ready:
            result["ready" if account.ready[wish.info_hash] else "waiting"] += 1
            continue
        reason = _refusal(db.get_virtual_item(wish.token), wish)
        if not reason and wish.token in tried:
            reason = "tried_today"
        if reason:
            refused[reason] += 1
        elif wish.info_hash not in seen:
            # Episodes of one season pack share a torrent.
            seen.add(wish.info_hash)
            missing.append(wish)
    if not missing:
        return result

    errors = sum(1 for call in calls if call["result"] in ("error", "no_answer"))
    room = min(MAX_CALLS_PER_RUN, MAX_CALLS_PER_HOUR - len(db.get_keep_ready_calls(1)),
               MAX_TITLES - held)
    if errors >= MAX_ERRORS:
        result["stopped"] = "paused_after_errors"
    elif (len(account.ids) >= config.QUOTA_WARN_TORRENT_COUNT
            or account.size_gb >= config.QUOTA_WARN_SIZE_GB):
        result["stopped"] = "account_limit"
    elif room <= 0:
        result["stopped"] = "own_limit"
    if result["stopped"]:
        result["waiting"] += len(missing)
        return result

    cached = torbox.check_cached_files([wish.info_hash for wish in missing], raise_on_error=True)
    for wish in missing:
        if wish.info_hash not in cached:
            refused["not_held_by_torbox"] += 1
            continue
        if result["stopped"] or room <= 0:
            result["waiting"] += 1
            continue
        if playback_guard.active():
            result["stopped"] = "playback"
            result["waiting"] += 1
            continue
        room -= 1  # for the call, whatever the answer
        try:
            outcome = _add_locked(wish, account)
        except _Stop as stop:
            result["stopped"] = str(stop)
            result["waiting"] += 1
            continue
        finally:
            result["held"] = len(db.get_keep_ready_torrents())
        if outcome == "added":
            result["added"] += 1
        else:
            refused[outcome] += 1
    return result


def run_once() -> dict:
    """One pass: renew the list, then add what is missing."""
    if not enabled():
        _publish(None)
        return {"status": "off"}
    if not _run_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        if playback_guard.defer("keep_ready"):
            return {"status": "deferred"}
        try:
            wishes, refused = build_list()
        except Exception as exc:
            # Only the type: a request error can hold an address or a path.
            log.warning("Keep ready: the list could not be renewed (%s); nothing added, "
                        "the last list stays", type(exc).__name__)
            return {"status": "no_list"}
        db.save_keep_ready_list([tuple(wish) for wish in wishes])
        try:
            result = _fill(wishes, refused)
        except Exception as exc:
            log.warning("Keep ready: TorBox could not be checked (%s); nothing more is added "
                        "in this run", type(exc).__name__)
            return {"status": "no_account", "listed": len(wishes)}
        result.update(status="ok", listed=len(wishes), refused=dict(refused))
        log.info("Keep ready: listed=%d ready=%d added=%d waiting=%d held=%d refused=%s stopped=%s",
                 result["listed"], result["ready"], result["added"], result["waiting"],
                 result["held"], result["refused"], result["stopped"] or "no")
        _publish(result)
        return result
    finally:
        _run_lock.release()


def _publish(result: dict | None) -> None:
    try:
        import metrics_prom
        metrics_prom.record_keep_ready(result)
    except Exception as exc:
        log.debug("Keep ready: metrics failed: %s", type(exc).__name__)
