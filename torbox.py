import logging
import threading
import time
from collections import deque

import requests

from config import (
    TORBOX_BASE_URL as _TORBOX_BASE_URL_DEFAULT,
    TORBOX_POLL_INTERVAL_SEC,
    TORBOX_POLL_TIMEOUT_SEC,
)

log = logging.getLogger(__name__)


def _base_url() -> str:
    import settings
    return settings.get("TORBOX_BASE_URL", _TORBOX_BASE_URL_DEFAULT)


def _headers() -> dict[str, str]:
    import settings
    return {"Authorization": f"Bearer {settings.get('TORBOX_API_KEY', '')}"}


# ── createtorrent rate-limit visibility ───────────────────────────────────────
# TorBox limits POST /torrents/createtorrent to 60/hour per API token. We keep a
# rolling 1-hour log of every call (with the reason / caller) so the UI can show
# exactly what is consuming the quota.
_CREATETORRENT_LOG: deque = deque(maxlen=200)
_CREATETORRENT_LOCK = threading.Lock()
_CREATETORRENT_LOADED = False


def _load_createtorrent_from_db() -> None:
    """Populate in-memory log from DB on startup so counter survives restarts."""
    try:
        import db as _db
        since = time.time() - 3600
        for ts, reason in _db.get_createtorrent_log(since):
            _CREATETORRENT_LOG.append((ts, reason))
    except Exception as exc:
        log.debug("Could not load createtorrent log from DB: %s", exc)


def _persist_createtorrent(ts: float, reason: str) -> None:
    try:
        import db as _db
        _db.log_createtorrent(ts, reason)
    except Exception as exc:
        log.debug("Could not persist createtorrent log: %s", exc)


def _reserve_createtorrent_slot(reason: str) -> tuple[float, str]:
    """Atomically check both the hourly and per-minute budgets and reserve a
    slot in the same locked section, so two concurrent callers can't both
    pass the check before either recorded a call (the old check-then-record
    was two separate locked sections with the actual HTTP call in between,
    letting concurrent cold-starts collectively overshoot TorBox's real
    quota). Raises RateLimited if no budget remains; otherwise returns the
    log entry so the caller can roll it back if the API call itself fails."""
    global _CREATETORRENT_LOADED
    if not _CREATETORRENT_LOADED:
        _CREATETORRENT_LOADED = True
        _load_createtorrent_from_db()
    now = time.time()
    with _CREATETORRENT_LOCK:
        hour_count = sum(1 for ts, _ in _CREATETORRENT_LOG if ts >= now - 3600)
        min_count  = sum(1 for ts, _ in _CREATETORRENT_LOG if ts >= now - 60)
        # Background jobs stop early so playback and user requests always have
        # headroom (2026-09-16: pack consolidation held the budget at 58/60 all
        # day and a cold on-play re-add 404'd).
        background = reason in _BACKGROUND_REASONS
        hour_cap = _BACKGROUND_LIMIT_HOUR if background else _CREATETORRENT_LIMIT_HOUR - 2
        min_cap = _BACKGROUND_LIMIT_MIN if background else _CREATETORRENT_LIMIT_MIN - 1
        if hour_count >= hour_cap:
            log.warning("createtorrent [%s] SKIPPED  -  hourly quota %d/%d reached",
                        reason, hour_count, hour_cap)
            raise RateLimited(f"createtorrent hourly quota {hour_count}/{hour_cap} reached")
        if min_count >= min_cap:
            log.warning("createtorrent [%s] SKIPPED  -  per-minute burst %d/%d reached",
                        reason, min_count, min_cap)
            raise RateLimited(f"createtorrent per-minute burst {min_count}/{min_cap} reached")
        entry = (now, reason)
        _CREATETORRENT_LOG.append(entry)
        log.info("createtorrent [%s] (%d/60h, %d/10m): reserving slot",
                  reason, hour_count + 1, min_count + 1)
        return entry


def _release_createtorrent_slot(entry: tuple[float, str]) -> None:
    """Undo a reservation when the API call never actually reached/was
    accepted by TorBox (network error, explicit 429, or non-2xx response)."""
    with _CREATETORRENT_LOCK:
        try:
            _CREATETORRENT_LOG.remove(entry)
        except ValueError:
            pass


def createtorrent_usage(window_sec: int = 3600) -> dict:
    """Return how many createtorrent calls happened in the last `window_sec`,
    broken down by reason. Used by the UI to explain rate-limit hits."""
    global _CREATETORRENT_LOADED
    if not _CREATETORRENT_LOADED:
        _CREATETORRENT_LOADED = True
        _load_createtorrent_from_db()
    cutoff = time.time() - window_sec
    with _CREATETORRENT_LOCK:
        recent = [(ts, reason) for ts, reason in _CREATETORRENT_LOG if ts >= cutoff]
    by_reason: dict[str, int] = {}
    for _, reason in recent:
        by_reason[reason] = by_reason.get(reason, 0) + 1
    oldest = min((ts for ts, _ in recent), default=None)
    return {
        "count": len(recent),
        "limit": 60,
        "window_sec": window_sec,
        "by_reason": by_reason,
        "oldest_ts": oldest,
        "resets_in_sec": int(oldest + window_sec - time.time()) if oldest else 0,
    }


_CREATETORRENT_LIMIT_HOUR = 60   # TorBox: 60/hour per IP
_CREATETORRENT_LIMIT_MIN  = 10   # TorBox: 10/min edge burst limit
# Unattended callers that can always wait for the next hour.
_BACKGROUND_REASONS = frozenset({"upgrade", "upgrade-pack", "cleanup-repair", "preload",
                                 "keep-ready"})
_BACKGROUND_LIMIT_HOUR = 40
_BACKGROUND_LIMIT_MIN  = 6


class RateLimited(Exception):
    """Raised (proactively) when the local createtorrent budget is exhausted, so
    we never even send a request we know TorBox will reject with 429."""


class AddRefused(RuntimeError):
    """TorBox answered and did not add the torrent. `code` is its error code."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


def _error_code(resp) -> str:
    try:
        return str((resp.json() or {}).get("error") or "")
    except (ValueError, AttributeError):
        return ""


def add_magnet(magnet: str, timeout: int = 30, reason: str = "unknown",
               only_cached: bool = False) -> dict:
    """Add a torrent to the account.

    only_cached asks TorBox to add it only when it holds the files already, and
    raises AddRefused with TorBox's code for every refusal. That includes
    DUPLICATE_ITEM, so the caller knows that the torrent is not its own."""
    url = f"{_base_url().rstrip('/')}/torrents/createtorrent"
    # Client-side guard: check both the 60/hour and the 10/minute edge limits,
    # and reserve the slot in the same locked step (see _reserve_createtorrent_slot).
    entry = _reserve_createtorrent_slot(reason)
    log.info("createtorrent [%s]: %s", reason, magnet[:80])
    try:
        data = {"magnet": magnet}
        if only_cached:
            data["add_only_if_cached"] = "true"
        resp = requests.post(url, headers=_headers(), data=data, timeout=timeout)
        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 60))
            log.warning("createtorrent [%s] got 429 from TorBox (Retry-After=%ds)  -  raising RateLimited",
                        reason, retry_after)
            raise RateLimited()
        if only_cached and 400 <= resp.status_code < 500:
            raise AddRefused(f"Torbox add refused: HTTP {resp.status_code}", _error_code(resp))
        resp.raise_for_status()
    except Exception:
        # TorBox never actually accepted this call - give the slot back.
        _release_createtorrent_slot(entry)
        raise
    _persist_createtorrent(*entry)
    payload = resp.json() or {}
    if only_cached and not payload.get("success", False):
        raise AddRefused("Torbox add refused", str(payload.get("error") or ""))
    if not payload.get("success", False):
        # DUPLICATE_ITEM means the torrent is already in TorBox  -  treat as success
        if payload.get("error") == "DUPLICATE_ITEM":
            log.info("Torbox: torrent already exists (DUPLICATE_ITEM), treating as success")
            invalidate_mylist_cache()
            return payload.get("data", {}) or {}
        raise RuntimeError(f"Torbox add failed: {payload}")
    data = payload.get("data", {}) or {}
    # Normalize: TorBox returns "torrent_id" for cached adds, "id" for others.
    if data.get("torrent_id") and not data.get("id"):
        data["id"] = data["torrent_id"]
    log.info("Torbox createtorrent response: %s (id=%s)", payload.get("detail") or data, data.get("id"))
    invalidate_mylist_cache()
    return data


def add_nzb(nzb_url: str, name: str | None = None, timeout: int = 30,
            reason: str = "unknown") -> dict:
    """POST /usenet/createusenetdownload, uploading the NZB file content.

    TorBox usenet API mirrors createtorrent: same 60/hour + 10/minute rate
    limits, returns the same payload shape. We reuse the createtorrent
    counter because TorBox enforces these limits jointly on the account.

    We fetch the NZB from `nzb_url` ourselves and upload it as a multipart
    file. Passing `link=<nzb_url>` does NOT work when the indexer URL is
    internal (e.g. http://prowlarr:9696/...) because TorBox's cloud cannot
    reach it (it 500s). The link form is kept only as a fallback for when the
    NZB cannot be fetched locally.
    """
    url = f"{_base_url().rstrip('/')}/usenet/createusenetdownload"
    entry = _reserve_createtorrent_slot(reason)
    log.info("createusenetdownload [%s]: %s", reason, name or "unnamed NZB")
    try:
        # Prefer uploading the NZB content. Internal indexer URLs are not
        # reachable from TorBox, so the link form is only a fallback.
        data = {"name": name} if name else {}
        nzb_bytes = None
        try:
            nzb_resp = requests.get(nzb_url, timeout=timeout)
            nzb_resp.raise_for_status()
            nzb_bytes = nzb_resp.content or None
        except requests.RequestException as exc:
            log.warning("createusenetdownload [%s] could not fetch NZB (%s)  -  falling back to link",
                        reason, exc)
        if nzb_bytes:
            fname = (name or "download").replace("/", "_")[:80] + ".nzb"
            resp = requests.post(url, headers=_headers(),
                                 files={"file": (fname, nzb_bytes, "application/x-nzb")},
                                 data=data, timeout=timeout)
        else:
            data["link"] = nzb_url
            resp = requests.post(url, headers=_headers(), data=data, timeout=timeout)
        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 60))
            log.warning("createusenetdownload [%s] got 429 from TorBox (Retry-After=%ds)",
                        reason, retry_after)
            raise RateLimited()
        resp.raise_for_status()
    except Exception:
        _release_createtorrent_slot(entry)
        raise
    _persist_createtorrent(*entry)
    payload = resp.json() or {}
    if not payload.get("success", False):
        if payload.get("error") == "DUPLICATE_ITEM":
            log.info("Torbox: usenet item already exists (DUPLICATE_ITEM), treating as success")
            return payload.get("data", {}) or {}
        raise RuntimeError(f"Torbox usenet add failed: {payload}")
    result = payload.get("data", {}) or {}
    # Normalize: surface the new id under both "id" and "usenet_id" so callers
    # don't have to care about the exact response key.
    if isinstance(result, dict):
        uid = result.get("usenet_download_id") or result.get("id")
        if uid is not None:
            result.setdefault("id", uid)
            result.setdefault("usenet_id", uid)
    invalidate_usenet_mylist_cache()
    log.info("Torbox createusenetdownload response: %s (id=%s)",
             payload.get("detail") or result,
             result.get("id") if isinstance(result, dict) else None)
    return result


_MYLIST_TTL_SECONDS = 45
_mylist_cache: dict = {"items": None, "ts": 0.0}
_mylist_lock = __import__("threading").Lock()

# TorBox answers 429 once the account hits its API ceiling. list_torrents pages
# the whole account, so a burst of cache misses (a Plex analyze sweep, say) can
# trip it. Without a cooldown the failure is self-sustaining: the exception
# escapes before anything is cached, so the next caller hits the API again and
# stays rate limited, and real playback 404s. Serve the last known list during
# the cooldown instead. RequestException keeps existing callers' handling.
class TorBoxRateLimited(requests.exceptions.RequestException):
    """TorBox returned 429; back off instead of retrying immediately."""


_MYLIST_COOLDOWN_DEFAULT = 60.0
_MYLIST_COOLDOWN_MAX = 300.0
_mylist_cooldown_until = 0.0


def _note_rate_limit(resp=None) -> None:
    """Open a cooldown window after a 429, honouring Retry-After when sane."""
    global _mylist_cooldown_until
    import time as _t
    delay = _MYLIST_COOLDOWN_DEFAULT
    header = (getattr(resp, "headers", None) or {}).get("Retry-After")
    if header:
        try:
            delay = float(header)
        except (TypeError, ValueError):
            pass
    delay = max(1.0, min(delay, _MYLIST_COOLDOWN_MAX))
    with _mylist_lock:
        _mylist_cooldown_until = max(_mylist_cooldown_until, _t.monotonic() + delay)
    log.warning("TorBox rate limited (429); pausing mylist calls for %.0fs", delay)


def _rate_limited_now() -> bool:
    import time as _t
    return _t.monotonic() < _mylist_cooldown_until


def _item_not_found(resp) -> bool:
    return resp.status_code in (200, 404) and _error_code(resp) == "ITEM_NOT_FOUND"


class ListingIncomplete(RuntimeError):
    """The account listing ended before its real end."""


def iter_torrents(timeout: int = 30, max_pages: int = 20, complete: bool = False):
    """Yield TorBox torrents a page at a time without retaining the full account.

    With complete=True the listing is fresh (TorBox's own copy can be ten
    minutes old) and either reaches its real end or raises: a caller that
    concludes something from what is NOT in the list must not work on half."""
    url = f"{_base_url().rstrip('/')}/torrents/mylist"
    seen_ids: set[int] = set()
    offset = 0
    limit = 1000
    for _ in range(max_pages):
        params = {"limit": limit, "offset": offset}
        if complete:
            params["bypass_cache"] = "true"
        resp = requests.get(url, headers=_headers(), timeout=timeout, params=params)
        if complete and offset and _item_not_found(resp):
            break
        if resp.status_code == 403:
            log.warning("TorBox mylist returned 403 - API key invalid or plan restriction")
            if complete:
                raise ListingIncomplete("403")
            return
        if resp.status_code == 429:
            _note_rate_limit(resp)
            raise TorBoxRateLimited("TorBox mylist rate limited (429)", response=resp)
        resp.raise_for_status()
        payload = resp.json() or {}
        page = payload.get("data", []) or []
        if complete and (payload.get("success") is not True or not isinstance(payload.get("data"), list)):
            raise ListingIncomplete("no list in the answer")
        new = [t for t in page if t.get("id") not in seen_ids]
        if complete and len(new) < len(page):
            # The list moved while it was read, so something may be missing.
            raise ListingIncomplete("pages overlap")
        if not new:
            break
        for item in new:
            yield item
        seen_ids.update(t["id"] for t in new)
        if len(page) < limit:
            break
        offset += limit
    else:
        if complete:
            raise ListingIncomplete("more pages than allowed")


def torrent_is_gone(torrent_id: int, timeout: int = 15) -> bool:
    """True only when TorBox says that the account does not have this torrent.
    Every other answer, and none, counts as "still there"."""
    try:
        return _item_not_found(requests.get(
            f"{_base_url().rstrip('/')}/torrents/mylist", headers=_headers(), timeout=timeout,
            params={"id": torrent_id, "bypass_cache": "true"}))
    except requests.RequestException:
        return False


def list_torrents(timeout: int = 30, force_refresh: bool = False,
                  max_pages: int = 20) -> list[dict]:
    """Return TorBox mylist (paged), cached for ~45s.

    max_pages caps how many 1000-item pages are fetched. The default 20 (20k
    items) keeps the hot-path callers (find_by_hash during materialize, usage
    summary) fast. Accounts larger than 20k must pass a higher value to see the
    whole list -- the spore-nfs cache-status sweep does, so cached titles beyond
    the recent 20k window are not wrongly served as stubs. The loop still stops
    early at the real end of the list, so a high cap costs nothing on small
    accounts; it only raises the anti-infinite-loop ceiling."""
    import time as _t
    cached = _mylist_cache["items"]
    age = _t.monotonic() - _mylist_cache["ts"]
    if not force_refresh:
        if cached is not None and age < _MYLIST_TTL_SECONDS:
            return cached
    if _rate_limited_now():
        if cached is not None:
            log.warning("TorBox rate limited; serving cached mylist (%d items, %.0fs old)",
                        len(cached), age)
            return cached
        raise TorBoxRateLimited("TorBox mylist rate limited and nothing cached to serve")
    try:
        all_items = list(iter_torrents(timeout=timeout, max_pages=max_pages))
    except TorBoxRateLimited:
        if cached is not None:
            log.warning("TorBox rate limited mid-refresh; serving cached mylist "
                        "(%d items, %.0fs old)", len(cached), age)
            return cached
        raise
    with _mylist_lock:
        _mylist_cache["items"] = all_items
        _mylist_cache["ts"] = _t.monotonic()
    return all_items


def invalidate_mylist_cache() -> None:
    """Drop the mylist cache so the next list_torrents() hits TorBox fresh."""
    with _mylist_lock:
        _mylist_cache["items"] = None
        _mylist_cache["ts"] = 0.0


def _matches_hash(item: dict, info_hash: str) -> bool:
    candidate = (item.get("hash") or "").lower()
    return candidate == info_hash.lower()


def find_by_hash(info_hash: str, force_refresh: bool = False) -> dict | None:
    for item in list_torrents(force_refresh=force_refresh):
        if _matches_hash(item, info_hash):
            return item
    return None


def find_by_id(torrent_id: int, timeout: int = 15) -> dict | None:
    """Fetch a single torrent by ID directly from TorBox  -  not limited to mylist top-1000."""
    if _rate_limited_now():
        log.warning("TorBox find_by_id(%s) skipped: rate-limit cooldown active", torrent_id)
        return None
    url = f"{_base_url().rstrip('/')}/torrents/mylist"
    try:
        resp = requests.get(url, headers=_headers(), timeout=timeout,
                            params={"id": torrent_id})
        if resp.status_code == 429:
            _note_rate_limit(resp)
            return None
        resp.raise_for_status()
        data = (resp.json() or {}).get("data")
        if isinstance(data, dict) and data.get("id") == torrent_id:
            return data
        if isinstance(data, list):
            for item in data:
                if item.get("id") == torrent_id:
                    return item
    except requests.RequestException as exc:
        log.warning("TorBox find_by_id(%s) failed: %s", torrent_id, exc)
    return None


# ── Usenet helpers ───────────────────────────────────────────────────────────
# TorBox's /usenet/* endpoints mirror /torrents/* 1:1 (same field names,
# same readiness flags). We keep a separate list cache because usenet items
# and torrents are tracked in different mylists.

_USENET_MYLIST_TTL_SECONDS = 45
_usenet_cache: dict = {"items": None, "ts": 0.0}
_usenet_lock = __import__("threading").Lock()


def list_usenet(timeout: int = 30, force_refresh: bool = False) -> list[dict]:
    """Return TorBox usenet mylist (all pages), cached ~45s."""
    import time as _t
    if not force_refresh:
        cached = _usenet_cache["items"]
        if cached is not None and (_t.monotonic() - _usenet_cache["ts"]) < _USENET_MYLIST_TTL_SECONDS:
            return cached
    url = f"{_base_url().rstrip('/')}/usenet/mylist"
    all_items: list[dict] = []
    seen_ids: set[int] = set()
    offset = 0
    limit = 1000
    for _ in range(20):
        try:
            resp = requests.get(url, headers=_headers(), timeout=timeout,
                                params={"limit": limit, "offset": offset})
            resp.raise_for_status()
        except requests.RequestException as exc:
            log.warning("TorBox usenet mylist failed: %s", exc)
            break
        payload = resp.json() or {}
        page = payload.get("data") or []
        if not page:
            break
        added = False
        for item in page:
            iid = item.get("id")
            if iid not in seen_ids:
                seen_ids.add(iid)
                all_items.append(item)
                added = True
        if not added or len(page) < limit:
            break
        offset += limit
    with _usenet_lock:
        _usenet_cache["items"] = all_items
        _usenet_cache["ts"] = _t.monotonic()
    return all_items


def invalidate_usenet_mylist_cache() -> None:
    with _usenet_lock:
        _usenet_cache["items"] = None
        _usenet_cache["ts"] = 0.0


def find_usenet_by_id(usenet_id: int, timeout: int = 15) -> dict | None:
    url = f"{_base_url().rstrip('/')}/usenet/mylist"
    try:
        resp = requests.get(url, headers=_headers(), timeout=timeout,
                            params={"id": usenet_id})
        resp.raise_for_status()
        data = (resp.json() or {}).get("data")
        if isinstance(data, dict) and data.get("id") == usenet_id:
            return data
        if isinstance(data, list):
            for item in data:
                if item.get("id") == usenet_id:
                    return item
    except requests.RequestException as exc:
        log.warning("TorBox find_usenet_by_id(%s) failed: %s", usenet_id, exc)
    return None


def find_usenet_by_nzb_url(nzb_url: str, force_refresh: bool = False) -> dict | None:
    """Locate a usenet item by source URL or its sha1-keyed dedup hash.

    TorBox doesn't echo back the original nzb link, so we match on the
    item name produced at submit time (we pass `name=stream.title` from
    processor) plus catch-all hash-suffix matching when stricter."""
    if not nzb_url:
        return None
    import hashlib as _hl
    key = _hl.sha1(nzb_url.encode()).hexdigest()
    for item in list_usenet(force_refresh=force_refresh):
        if key in str(item.get("magnet") or "") or key in str(item.get("source") or ""):
            return item
    return None


def get_user_info(timeout: int = 10) -> dict | None:
    """Return TorBox user info (subscription, plan, etc) or None on failure."""
    url = f"{_base_url().rstrip('/')}/user/me"
    try:
        resp = requests.get(url, headers=_headers(), timeout=timeout)
        resp.raise_for_status()
        return (resp.json() or {}).get("data") or {}
    except Exception as exc:
        log.debug("TorBox user info failed: %s", exc)
        return None


def get_usage_summary() -> dict:
    """Derived usage info: torrent count, total bytes, active-state breakdown."""
    items = list_torrents()
    total_bytes = sum(t.get("size") or 0 for t in items)
    states: dict[str, int] = {}
    for t in items:
        s = (t.get("download_state") or "unknown").lower()
        states[s] = states.get(s, 0) + 1
    return {
        "torrent_count": len(items),
        "total_bytes": total_bytes,
        "total_gb": round(total_bytes / 1e9, 1),
        "states": states,
    }


# Track last warning to avoid spamming
_last_quota_warn: dict[str, float] = {}


def check_quota_and_warn(threshold_count: int = 200, threshold_gb: int = 4000) -> None:
    """Notify if torrent count or total size approaches the configured threshold.
    Re-warns at most once every 6 hours per metric."""
    import time
    import db
    import notify
    summary = get_usage_summary()
    now = time.monotonic()
    for metric, value, limit, fmt in (
        ("count", summary["torrent_count"], threshold_count, "%d torrents"),
        ("size", summary["total_gb"], threshold_gb, "%.1f GB"),
    ):
        if value < limit * 0.8:
            continue
        if now - _last_quota_warn.get(metric, 0) < 6 * 3600:
            continue
        _last_quota_warn[metric] = now
        msg = f"TorBox usage approaching limit: {fmt % value} (threshold {limit})"
        log.warning(msg)
        db.log_activity("quota_warn", "TorBox", msg, False)
        notify.send("TorBox quota warning", msg, success=False)


def delete_torrent(torrent_id: int, timeout: int = 15) -> bool:
    url = f"{_base_url().rstrip('/')}/torrents/controltorrent"
    try:
        resp = requests.post(
            url, headers=_headers(),
            json={"torrent_id": torrent_id, "operation": "delete"},
            timeout=timeout,
        )
        resp.raise_for_status()
        log.info("Deleted TorBox torrent %s", torrent_id)
        invalidate_mylist_cache()
        return True
    except Exception as exc:
        log.warning("Delete torrent %s failed: %s", torrent_id, exc)
        return False


def check_cached(hashes: list[str], timeout: int = 15) -> set[str]:
    """Return the subset of hashes that TorBox has cached (instant download available)."""
    if not hashes:
        return set()
    import db
    normalized = list(dict.fromkeys(value.lower() for value in hashes if value))
    known_cached, known_uncached = db.get_provider_cache_status("torbox", normalized)
    pending = [value for value in normalized
               if value not in known_cached and value not in known_uncached]
    if not pending:
        log.debug("TorBox cache check served %d hash status(es) from durable cache",
                  len(normalized))
        return known_cached
    _BATCH = 100
    if len(pending) > _BATCH:
        cached = set(known_cached)
        for i in range(0, len(pending), _BATCH):
            cached |= check_cached(pending[i:i + _BATCH], timeout=timeout)
        log.info("TorBox cache check: %d/%d hashes cached (batched)",
                 len(cached), len(normalized))
        return cached
    url = f"{_base_url().rstrip('/')}/torrents/checkcached"
    params = {"hash": ",".join(pending), "format": "object"}
    try:
        resp = requests.get(url, headers=_headers(), params=params, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.warning("TorBox checkcached failed: %s", exc)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (429, 403) or "429" in str(exc) or "403" in str(exc):
            # 429 = rate limited; 403 = API key invalid / plan restriction.
            raise RateLimited(f"checkcached {status or 'error'}")
        # 5xx or network error: TorBox is temporarily unavailable.
        # Raise so callers treat this as _SEARCH_UNAVAILABLE (30s cooldown)
        # instead of silently returning an empty set that causes a false 6h miss.
        raise RuntimeError(f"TorBox checkcached unavailable: {exc}")
    data = (resp.json() or {}).get("data") or {}
    fresh_cached = {h.lower() for h in data.keys()}
    db.set_provider_cache_status("torbox", fresh_cached, pending)
    cached = known_cached | fresh_cached
    log.info("TorBox cache check: %d/%d hashes cached (%d API checked)",
             len(cached), len(normalized), len(pending))
    return cached


def check_cached_files(hashes: list[str], timeout: int = 15,
                       list_files: bool = False,
                       raise_on_error: bool = False) -> dict[str, dict]:
    """Like check_cached(), but keeps the per-hash size/name info that
    TorBox's checkcached response already includes for free. Used to answer
    "how big is this" without add_magnet/materialize -- no torrent is added
    to the account, this is a pure cache-status lookup.

    Single-file torrents report size/name at the top level; multi-file
    torrents (season packs) additionally carry a "files" list -- callers
    that need one specific episode should look there first and fall back
    to the top-level entry otherwise. list_files=True asks TorBox for every
    file of multi-file torrents, which the movie collection check needs."""
    if not hashes:
        return {}
    _BATCH = 100
    if len(hashes) > _BATCH:
        out: dict[str, dict] = {}
        for i in range(0, len(hashes), _BATCH):
            out.update(check_cached_files(hashes[i:i + _BATCH], timeout=timeout,
                                          list_files=list_files, raise_on_error=raise_on_error))
        return out
    url = f"{_base_url().rstrip('/')}/torrents/checkcached"
    params = {"hash": ",".join(hashes), "format": "object"}
    if list_files:
        params["list_files"] = "true"
    try:
        resp = requests.get(url, headers=_headers(), params=params, timeout=timeout)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.warning("TorBox checkcached (files) failed: %s", exc)
        if raise_on_error:
            raise
        return {}
    response = resp.json() or {}
    if raise_on_error and response.get('success') is False:
        raise requests.RequestException('cache listing provider refused')
    data = response.get("data") or {}
    normalized = {h.lower(): v for h, v in data.items()}
    try:
        import db
        db.set_provider_cache_status("torbox", set(normalized), hashes)
    except Exception:
        pass
    return normalized


def title_exists(title: str) -> bool:
    """Return True if any torrent in mylist appears to match the given title."""
    needle = title.lower()
    for item in list_torrents():
        name = (item.get("name") or "").lower()
        if needle in name or name in needle:
            return True
    return False


def _is_ready(item: dict) -> bool:
    state = (item.get("download_state") or "").lower()
    # A torrent TorBox has purged (expired) or lost (reported missing) still
    # reports download_finished=True, but its files are gone so requestdl returns
    # HTTP 500. Treat these terminal-dead states as not ready BEFORE the
    # download_finished short-circuit: the probe then skips the item instead of
    # poisoning the whole pass, and a live play re-adds it via catbox.
    if state in ("expired", "reported missing"):
        return False
    if item.get("download_finished"):
        return True
    return state in ("cached", "completed", "uploading", "metadl_done")


def wait_until_ready_usenet(usenet_id: int, timeout: int | None = None) -> dict | None:
    """Poll TorBox until the usenet download reports completion.

    Same semantics as wait_until_ready but against /usenet/mylist. Usenet
    downloads typically take several minutes from submit to completion
    (vs torrent cached-add which is instant), so callers should pass a
    generous timeout for first-play materialization.
    """
    limit = TORBOX_POLL_TIMEOUT_SEC if timeout is None else timeout
    deadline = time.monotonic() + limit
    last_state: str | None = None
    while time.monotonic() < deadline:
        item = find_usenet_by_id(usenet_id)
        if item is None:
            log.debug("Usenet %s not in mylist yet", usenet_id)
        else:
            state = item.get("download_state") or ""
            progress = item.get("progress") or 0
            if state != last_state:
                log.info("TorBox usenet state: %s (progress=%.2f%%)",
                         state, float(progress) * 100)
                last_state = state
            if _is_ready(item):
                log.info("TorBox usenet reports ready: id=%s", usenet_id)
                return item
        time.sleep(TORBOX_POLL_INTERVAL_SEC)
    log.warning("Timed out waiting for TorBox usenet id=%s to finish", usenet_id)
    return find_usenet_by_id(usenet_id)


def wait_until_ready(info_hash: str, timeout: int | None = None,
                     torrent_id: int | None = None) -> dict | None:
    """Poll Torbox until the torrent reports completion or the timeout is reached.
    timeout defaults to TORBOX_POLL_TIMEOUT_SEC; pass a smaller value for
    latency-sensitive paths like on-play re-materialization.
    When torrent_id is given, uses find_by_id (single direct API call) instead
    of scanning the full mylist  -  faster and not limited to the top 1000."""
    limit = TORBOX_POLL_TIMEOUT_SEC if timeout is None else timeout
    deadline = time.monotonic() + limit
    last_state: str | None = None
    while time.monotonic() < deadline:
        item = find_by_id(torrent_id) if torrent_id else find_by_hash(info_hash)
        if item is None:
            log.debug("Torrent %s not in mylist yet", info_hash)
        else:
            state = item.get("download_state") or ""
            progress = item.get("progress") or 0
            if state != last_state:
                log.info("Torbox state: %s (progress=%.2f%%)", state, float(progress) * 100)
                last_state = state
            if _is_ready(item):
                log.info("Torbox reports torrent ready: %s", info_hash)
                return item
        time.sleep(TORBOX_POLL_INTERVAL_SEC)
    log.warning("Timed out waiting for Torbox to make %s available", info_hash)
    return find_by_id(torrent_id) if torrent_id else find_by_hash(info_hash)
