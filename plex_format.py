"""Tell Plex at once when the video format of one stub has changed.

A stub starts with a guess and is corrected at the first play, when the real file is
known. When the title is opened next, Plex takes over the new stub's size and hash but
does not read its format, and later folder scans see nothing changed. So Plex keeps the
old format, and players get the wrong stream. This asks Plex to analyze that one title.

A call is withheld when the last available checks show that
  - a part of the title lies outside the stub libraries,
  - Plex is set to make markers or preview pictures, or the enrichment job runs
    (it puts real files in the place of stubs),
  - the title is being played at that moment.
The last two are tried again every few seconds, for up to four hours. Session reads
are not a fence: a play can start and stop between checks, so a quiet result is not
proof that playback and analysis did not overlap.

Plex answers the call at once and may do the work much later. So the call is written into
the enrichment job's lock file before it is sent, and stays there until Plex has shown
that it is finished: see settle(). As long as it is there the enrichment job does not put
real files in place and no further title is sent, also after a restart.
"""
from __future__ import annotations

import fcntl
import logging
import os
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
FORGET_SECONDS = 24 * 3600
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
    keys = [node.get("ratingKey") for node in root]
    if any(not key or not key.isascii() or not key.isdigit() for key in keys):
        raise RuntimeError("unidentifiable session")
    return set(keys)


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
    if key in _playing():
        return "wait"
    # An analysis that is running now could be taken for ours later.
    return "all wait" if enrichment._analysis_activities() else ""


def settle(lock, seconds: float) -> str:
    """Has Plex finished the last call? Only for the holder of the enrichment lock.

    "" when no call is open, "corrected" or "still wrong" when it is finished, and
    "unclear" when it may still come. A call that only waits in Plex does not show up in
    its activities, so an empty list alone proves nothing. Finished means that nothing is
    being analyzed, twice in a row, and that the format is right, or an analysis was seen
    before, or the call is a day old.
    """
    lock.seek(0)
    call, complete, seen = lock.read().partition("\n")
    if not complete:        # written before the call is sent, so half a line was never sent
        lock.truncate(0)
        return ""
    key, video_format, sent = call.split(" ")
    end = time.monotonic() + seconds
    quiet = 0
    while True:
        try:
            parts = _media(enrichment._candidate_node(key))
        except Exception:
            parts = []
        right = bool(parts) and all(_is_stub(file) and stored == video_format for stored, file in parts)
        try:
            running = bool(enrichment._analysis_activities())
        except Exception:
            running = None
        if running and not seen:
            seen = "seen\n"
            lock.write(seen)
            lock.flush()
        if running is False and (right or seen or time.time() - int(sent) > FORGET_SECONDS):
            quiet += 1
        else:
            quiet = 0
        if quiet == 2:
            lock.truncate(0)
            return "corrected" if right else "still wrong"
        if not quiet and time.monotonic() >= end:
            return "unclear"
        time.sleep(2)


def _playback_unclear(key: str) -> bool:
    """After a call, missing session evidence must not become a success."""
    try:
        return key in _playing()
    except Exception:
        return True


def refresh_one(token: str, video_format: str) -> str:
    """One title: "corrected", "already right", "still wrong", "unclear", "left alone",
    "wait", or "all wait" when the reason holds for every title."""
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
        if settle(lock, 0) == "unclear":
            return "all wait"
        outcome = _look(token, video_format)
        if outcome:
            return outcome
        key = _keys[token]
        # A separate session check cannot fence playback, but it narrows the window.
        if key in _playing():
            return "wait"
        lock.write(f"{key} {video_format} {int(time.time())}\n")
        lock.flush()
        os.fsync(lock.fileno())
        _sent.append(time.monotonic())
        response = enrichment._plex_request("PUT", f"/library/metadata/{key}/analyze")
        played = _playback_unclear(key)
        if response.status_code != 200:
            if response.status_code < 500:      # refused; anything else may still be done
                lock.truncate(0)
            raise RuntimeError(f"HTTP {response.status_code}")
        outcome = settle(lock, SETTLE_SECONDS)
        if played or (outcome == "corrected" and _playback_unclear(key)):
            return "unclear"
        return outcome
