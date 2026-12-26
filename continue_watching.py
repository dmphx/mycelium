"""Continue Watching priority: query Jellyfin for in-progress series, find the
next unaired/missing episode, and bump it to the front of monitor's search queue.
"""
import logging
import re

import requests

import config
import db
import jellyfin
import monitor
import settings as _settings

log = logging.getLogger(__name__)


def _jellyfin_resume_items() -> list[dict]:
    """Items currently being watched across all users."""
    jellyfin_url = (_settings.get("JELLYFIN_URL", config.JELLYFIN_URL) or "").strip()
    jellyfin_key = (_settings.get("JELLYFIN_API_KEY", config.JELLYFIN_API_KEY) or "").strip()
    if not (jellyfin_url and jellyfin_key):
        return []
    base = jellyfin_url.rstrip('/')
    headers = jellyfin.auth_header(jellyfin_key)
    try:
        response = requests.get(f"{base}/Users", headers=headers, timeout=8,
                                allow_redirects=False)
        response.raise_for_status()
        if response.status_code != 200:
            return []
        users = response.json()
        if not isinstance(users, list) or len(users) > 100:
            return []
    except (requests.RequestException, ValueError):
        log.debug("Jellyfin user list unavailable")
        return []

    items = []
    seen = set()
    for user in users:
        if not isinstance(user, dict) or not isinstance(user.get("Policy"), dict):
            continue
        if user["Policy"].get("IsDisabled") is not False:
            continue
        ident = user.get("Id")
        if not isinstance(ident, str) or not re.fullmatch(
                r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})", ident):
            continue
        ident = "".join(ident.split("-")).lower()
        if ident in seen:
            continue
        seen.add(ident)
        try:
            response = requests.get(f"{base}/Users/{ident}/Items/Resume",
                                    params={"Limit": 50}, headers=headers,
                                    timeout=8, allow_redirects=False)
            response.raise_for_status()
            if response.status_code != 200:
                continue
            payload = response.json()
            rows = payload.get("Items") if isinstance(payload, dict) else None
            if isinstance(rows, list) and len(rows) <= 50:
                items.extend(row for row in rows if isinstance(row, dict))
        except (requests.RequestException, ValueError):
            log.debug("Jellyfin resume fetch unavailable")
    return items


def prioritize_next_episodes() -> int:
    """For each in-progress series in Jellyfin, search for its next wanted episode."""
    items = _jellyfin_resume_items()
    if not items:
        return 0
    priorities = 0
    series_items = [i for i in items if i.get("Type") == "Episode"]
    # Use SeriesName to match our monitored series
    monitored = {s["title"]: s for s in db.get_all_monitored_series()}
    wanted = db.get_wanted_episodes()
    seen_series = set()
    for it in series_items:
        series_name = it.get("SeriesName")
        if not isinstance(series_name, str) or series_name not in monitored:
            continue
        m = monitored[series_name]
        if m["imdb_id"] in seen_series:
            continue
        seen_series.add(m["imdb_id"])
        # Find lowest (season, episode) still wanted for this series
        ours = sorted(
            [w for w in wanted if w["imdb_id"] == m["imdb_id"]],
            key=lambda w: (w["season"], w["episode"]),
        )
        if not ours:
            continue
        next_ep = ours[0]
        log.info("ContinueWatching: prioritizing %s S%02dE%02d",
                 series_name, next_ep["season"], next_ep["episode"])
        try:
            monitor.search_episode_now(
                m["imdb_id"], series_name, next_ep["season"], next_ep["episode"],
            )
            priorities += 1
        except Exception as exc:
            log.warning("ContinueWatching: search failed for %s: %s", series_name, exc)
    return priorities
