"""Tell Plex at once when the video format of one stub has changed.

A stub starts with a guess and is corrected at the first play, when the real file is
known. When the title is opened next, Plex takes over the new stub's size and hash but
does not read its format, and later folder scans see nothing changed. So Plex keeps the
old format, and players get the wrong stream. This asks Plex to analyze that one title.

An analyze call may only ever read a stub. So it is not sent when
  - a part of the title lies outside the stub libraries,
  - Plex is set to make markers or preview pictures, or the enrichment job runs
    (it puts real files in the place of stubs),
  - the title is being played at that moment.
The last two are tried again every few seconds, for up to four hours.
"""
from __future__ import annotations

import fcntl
import logging
import threading
import time
from collections import OrderedDict, deque

import config
import db
import enrichment
import media_servers

log = logging.getLogger(__name__)

RETRY_SECONDS = 10
GIVE_UP_SECONDS = 4 * 3600
SETTLE_SECONDS = 60
MAX_WAITING = 30

_wake = threading.Condition()
_waiting: "OrderedDict[str, tuple[str, float]]" = OrderedDict()   # token -> (format, deadline)
_keys: dict[str, str] = {}                                        # token -> Plex id, while it waits
_sent: deque = deque()                                            # times of the calls of the last hour
_worker: threading.Thread | None = None


def notice(token: str, video_format: str | None) -> bool:
    """Queue one title. Returns at once; False when the notice is off or can't be used."""
    global _worker
    video_format = (video_format or "").lower()
    if not config.PLEX_FORMAT_NOTICE_ENABLED or not token or not video_format:
        return False
    with _wake:
        if token not in _waiting and len(_waiting) >= MAX_WAITING:
            return False
        _waiting[token] = (video_format, time.monotonic() + GIVE_UP_SECONDS)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="plex-format", daemon=True)
            _worker.start()
        _wake.notify()
    return True


def _work() -> None:
    while True:
        with _wake:
            while not _waiting:
                _wake.wait()
        pass_over_waiting()
        with _wake:
            if _waiting:
                _wake.wait(RETRY_SECONDS)


def pass_over_waiting() -> None:
    """Try every waiting title once, one at a time."""
    with _wake:
        batch = list(_waiting.items())
    for token, (video_format, deadline) in batch:
        try:
            outcome = refresh_one(token, video_format)
        except Exception as exc:  # a notice must never harm the playback that caused it
            outcome = "failed"
            log.warning("Plex format notice failed: %s", type(exc).__name__)
        if outcome in ("wait", "all wait") and time.monotonic() < deadline:
            if outcome == "all wait":
                return
            continue
        with _wake:
            key = _keys.get(token, "not found")
            if _waiting.get(token) == (video_format, deadline):     # not queued anew meanwhile
                del _waiting[token]
                _keys.pop(token, None)
        log.info("Plex format notice, Plex id %s: %s", key,
                 "gave up waiting" if outcome.endswith("wait") else outcome)


def _media(node) -> list[tuple[str, str]]:
    """(stored format, file) of every part of one title."""
    return [((media.get("videoCodec") or "").lower(), part.get("file") or "")
            for media in node if media.tag == "Media" for part in media if part.tag == "Part"]


def _is_stub(file: str) -> bool:
    roots = (media_servers.PLEX_MOVIE_ROOT, media_servers.PLEX_TV_ROOT)
    return ".." not in file.split("/") and any(file.startswith(root.rstrip("/") + "/") for root in roots)


def _playing() -> set[str]:
    response = enrichment._plex_request("GET", "/status/sessions", timeout=5)
    response.raise_for_status()
    root = enrichment.ET.fromstring(response.content)
    if root.tag != "MediaContainer" or int(root.get("size", "-1")) != len(root):
        raise RuntimeError("unexpected session list")
    return {str(node.get("ratingKey")) for node in root}


def _may_send() -> bool:
    now = time.monotonic()
    while _sent and now - _sent[0] > 3600:
        _sent.popleft()
    return len(_sent) < config.PLEX_FORMAT_NOTICE_PER_HOUR


def _find(token: str) -> str:
    item = db.get_virtual_item(token)
    if not item:
        return ""
    targets, _failures = enrichment._resolve_batch([item])
    key = str((targets.get(token) or {}).get("rating_key") or "")
    return key if key.isdigit() else ""


def _look(token: str, video_format: str) -> str:
    """Reads only. "" when the call may be sent now, otherwise the outcome."""
    preferences = enrichment._read_preferences()
    if any(preferences.get(name) != "never" for name in enrichment._ANALYSIS_SETTINGS):
        return "all wait"
    key = _keys.get(token) or _find(token)
    if not key:
        return "left alone"
    _keys[token] = key
    parts = _media(enrichment._candidate_node(key))
    if not parts or not all(_is_stub(file) for _, file in parts):
        return "left alone"
    if all(stored == video_format for stored, _ in parts):
        return "already right"
    return "wait" if key in _playing() else ""


def refresh_one(token: str, video_format: str) -> str:
    """One title: "corrected", "already right", "still wrong", "left alone", "wait",
    or "all wait" when the reason holds for every title."""
    if not _may_send():
        return "left alone"
    # The enrichment job skips a whole run when it meets this lock, so a title that only
    # waits must not take it. Under the lock everything is looked at once more.
    outcome = _look(token, video_format)
    if outcome:
        return outcome
    with open(enrichment._PROCESS_LOCK_PATH, "a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "all wait"
        outcome = _look(token, video_format)
        if outcome:
            return outcome
        key = _keys[token]
        _sent.append(time.monotonic())
        response = enrichment._plex_request("PUT", f"/library/metadata/{key}/analyze")
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        end = time.monotonic() + SETTLE_SECONDS
        while time.monotonic() < end:
            time.sleep(2)
            if all(stored == video_format for stored, _ in _media(enrichment._candidate_node(key))):
                return "corrected"
    return "still wrong"
