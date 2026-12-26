import logging
from redact import safe_exc
import os
import re
import struct
import threading
import time
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape, quoteattr as _xml_quoteattr

import requests as req_lib

_maintenance_lock = threading.Lock()  # prevents migrate + repair running simultaneously

import db
import jellyfin
import settings
import torbox as torbox_mod
import config as cfg
from config import MEDIA_PATH, TORBOX_BASE_URL as _TORBOX_BASE_URL_DEFAULT, SPORE_MEDIA_PATH
from io_utils import atomic_write_bytes, atomic_write_text

log = logging.getLogger(__name__)

_VIDEO_EXTS = {'.mkv', '.mp4', '.avi', '.m4v', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.webm'}

# Episodes run past 99 on soaps and daily shows (Coronation Street S67E192), and
# seasons past 99 too (House Hunters International S157, year seasons S2024). The
# trailing guard stops a long number from being read as its first two digits.
_EP_RE = re.compile(r'[Ss](\d{1,4})[Ee](\d{1,4})(?!\d)', re.IGNORECASE)
# Alternate "season x episode" naming, e.g. "12x89", "02x10", "1x06".
# Guarded so it does not match resolutions ("1920x1080") or codecs ("x264").
# Its widths stay 2+2: a wider form reads "1280x720" as S1280E720.
_EP_ALT_RE = re.compile(r'(?<!\d)(\d{1,2})x(\d{2})(?!\d)')
# Loose season/episode naming used by anime packs, e.g. "S4 - 01", "S157 - 01".
# The episode stays 1-3 digits: four would read a pack's year ("S01.2024") as one.
_EP_LOOSE_RE = re.compile(r'(?<![A-Za-z0-9])[Ss](\d{1,4})[\s._-]+(?:[Ee][Pp]?[\s._-]*)?(\d{1,3})(?![A-Za-z0-9])')
# Standalone absolute episode tag with no season, e.g. "E0052", "EP283".
# The lookbehind rejects the E of a seasonal "S01E05" (preceded by a digit).
_ABS_RE = re.compile(r'(?<![A-Za-z0-9])E(?:P(?:ISODE)?)?[\s._-]*(\d{2,4})(?![A-Za-z0-9])', re.IGNORECASE)
# Season-only pack names ("Show.S157.1080p", "Show Season 2024") take the same
# 1-4 digit seasons; the word boundary after the digits is their no-digit guard.
_SEASON_WORD_RE = re.compile(r'\bSeason\s+(\d{1,4})\b', re.IGNORECASE)
_SEASON_RE = re.compile(r'\bS(\d{1,4})\b', re.IGNORECASE)
_YEAR_RE = re.compile(r'(?<!\d)((?:19|20)\d{2})(?!\d)')
# Strip leading site/group prefixes from torrent names before parsing:
#   [DEVIL-TORRENTS PL]  /  rutor.info  /  www.UIndex.org  /  HIDRATORRENTS.ORG  etc.
_SITE_PREFIX_RE = re.compile(
    r'^(?:\[[^\]]*\]\s*|(?:www\.|https?://)\S+\s*|'
    r'(?:rutor|hidratorrents|warmachine|xtorrenty|superseed|byethost\d*|'
    r'uindex|devil-torrents)\s*[\.\-]?\s*(?:info|org|pl|com|net)?\s*[-– - \s]*)+'
    , re.IGNORECASE,
)
# Strip leading Cyrillic block (keeps Latin title when torrent has both)
_CYRILLIC_PREFIX_RE = re.compile(r'^[Ѐ-ӿ\s\(\)\[\]\.,\-– - «»]+')
_JUNK_RE = re.compile(
    r'\s*\b(?:2160[pi]?|4K|UHD|1080[pi]?|720[pi]?|480[pi]?|HDTV|WEB[-.]?DL|WEBRip|WEB\b|'
    r'BluRay|BDRip|DVDRip|REMUX|HEVC|x\.?265|x\.?264|AVC|H\.?26[45]|'
    r'AAC\d*|DTS(?:-HD)?|AC3|EAC3|Atmos|TrueHD|HDR(?:10)?|DV|DoVi|SDR|10[Bb]it|8[Bb]it|'
    r'PROPER|REPACK|EXTENDED|DC|THEATRICAL|UNRATED|IMAX|'
    r'YIFY|YTS|NTb|SPARKS|FGT|RARBG|ettv|eztv)\b.*$',
    re.IGNORECASE,
)
_SAFE_RE = re.compile(r'[/\\:*?"<>|]')
_TRAILER_RE = re.compile(
    r'\b(trailer|sample|extras?|featurette|bonus|deleted[. _-]?scenes?|'
    r'behind[. _-]the[. _-]scenes|making[. _-]of|promo|teaser)\b',
    re.IGNORECASE,
)
_MIN_MOVIE_SIZE = 200 * 1024 * 1024  # 200 MB  -  anything smaller is likely a trailer/sample


# =============================================================================
# SHARED UTILITIES
# Naam-parsing, pad-opbouw, bestandsdetectie.
# Gebruikt door zowel Jellyfin .strm als Plex Spore -- voorzichtig wijzigen.
# =============================================================================

def _is_video(name: str) -> bool:
    return Path(name).suffix.lower() in _VIDEO_EXTS


def _is_trailer(file: dict) -> bool:
    return bool(_TRAILER_RE.search(file.get('name') or ''))


def _pick_main_movie_file(files: list[dict]) -> dict | None:
    """Return the best video file for a movie torrent: largest non-trailer file."""
    videos = [f for f in files if _is_video(f.get('name') or '')]
    if not videos:
        return None
    non_trailer = [f for f in videos if not _is_trailer(f)]
    if not non_trailer:
        return None
    big = [f for f in non_trailer if (f.get('size') or 0) >= _MIN_MOVIE_SIZE]
    return max(big or non_trailer, key=lambda f: f.get('size') or 0)


def _file_episode(name: str) -> tuple[int, int] | None:
    """Parse (season, episode) from common compact and loose file names."""
    s = _clean(name)
    m = _EP_RE.search(s) or _EP_ALT_RE.search(s) or _EP_LOOSE_RE.search(s)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _file_absolute(name: str) -> int | None:
    """Parse a standalone absolute episode number (e.g. 'E0052') from a file name.

    Only for files with no SxxExx/NNxNN tag; used as a guarded fallback for
    packs that number by a single running count (common in anime).
    """
    m = _ABS_RE.search(_clean(name))
    return int(m.group(1)) if m else None


_FORMAT_NUMS = {240, 264, 265, 360, 480, 576, 720, 1080, 1440, 2160}


def _file_has_absolute(name: str, n: int) -> bool:
    """True if the file name carries absolute number ``n`` as a standalone
    episode token (handles '- 154', 'E0154', '154.', zero padding), but not
    when the digits are part of a codec (h.264/x265), resolution (1080p),
    bit depth (10bit) or another number.
    """
    n = int(n)
    if n in _FORMAT_NUMS:          # never match on a codec/resolution number
        return False
    for m in re.finditer(r'(?<![0-9])0*%d(?![0-9])' % n, name):
        i, j = m.start(), m.end()
        before = name[i - 1] if i > 0 else ' '
        after = name[j] if j < len(name) else ' '
        if before not in ' -_.[(#eE':                  # require an episode delimiter
            continue
        if re.search(r'[hx]\.?$', name[:i], re.IGNORECASE):   # codec h.264 / x264
            continue
        if after in 'piPI':                            # resolution 1080p / 720i
            continue
        if name[j:j + 3].lower() == 'bit':             # 10bit / 8bit
            continue
        return True
    return False


def _pick_episode_file(files: list[dict], season: int, episode: int,
                       absolute: int | None = None,
                       imdb_id: str | None = None) -> dict | None:
    """Pick the file in a (season) pack for one episode.

    Safest first:
      1. A file whose name tags exactly this episode (SxxExx or NNxNN);
         largest if several.
      2. No tagged match: never return a file whose name tags a DIFFERENT
         episode. That was the old 'largest file' fallback, which silently
         served the wrong episode for packs where the wanted file lacked a
         tag (e.g. an E01 carrying the generic release name). Only accept an
         untagged file, and only when it is unambiguous (exactly one untagged
         video). Otherwise return None so the caller re-scrapes instead of
         playing the wrong episode.
    """
    want = (int(season), int(episode))
    videos = [f for f in files
              if _is_video(f.get('name') or '') and not _is_trailer(f)]
    if not videos:
        return None
    matched = [f for f in videos if _file_episode(f.get('name') or '') == want]
    if matched:
        return max(matched, key=lambda f: f.get('size') or 0)
    # TMDB numbers some seasons by a running count (One Piece S09 = 53..73)
    # while season packs tag their files per season (S09E01). Match the
    # per-season tag of the same episode.
    alias = None
    if imdb_id:
        import episode_scheme
        alias = episode_scheme.per_season_number(imdb_id, int(season), int(episode))
    if alias is not None:
        aliased = [f for f in videos
                   if _file_episode(f.get('name') or '') == (int(season), alias)]
        if aliased:
            return max(aliased, key=lambda f: f.get('size') or 0)
    # Absolute numbering: packs that name files by a single running number with
    # no SxxExx (e.g. anime "E0052").  Accept only when the request's episode
    # number equals exactly one untagged file's absolute number, so the worst
    # case is a miss (fail closed), never a wrong-episode guess.
    abs_hits = [f for f in videos
                if _file_episode(f.get('name') or '') is None
                and _file_absolute(f.get('name') or '') == int(episode)]
    if len(abs_hits) == 1:
        return abs_hits[0]
    # Cross-scheme absolute (anime): the caller resolved this episode's absolute
    # number via TheXEM. Match a file carrying that number in any scheme, e.g.
    # request S20E15 -> absolute 446 -> "Naruto Shippuden - 446". Single hit only.
    if absolute and int(absolute) != int(episode):
        xem_hits = [f for f in videos
                    if _file_episode(f.get('name') or '') is None
                    and _file_has_absolute(f.get('name') or '', int(absolute))]
        if len(xem_hits) == 1:
            return xem_hits[0]
    untagged = [f for f in videos if _file_episode(f.get('name') or '') is None]
    if len(untagged) == 1:
        return untagged[0]
    return None


def spore_item_size(entry: dict, item: dict) -> int:
    """Return the byte size of the file represented by one Spore token.

    TorBox cache results describe a whole torrent.  For season packs, using the
    largest file (or the torrent's aggregate size) advertises the wrong NFS file
    length for nearly every episode.  Plex then reads beyond the selected
    episode's real CDN object and receives EIO/HTTP 416 near playback start.

    Prefer the materialized ``file_id`` when available, then use the strict
    episode-name matcher.  If an episode cannot be identified, fail closed with
    size zero so Spore keeps serving the small stub instead of publishing a
    confidently wrong length.
    """
    if item.get('episode_file_proof') is not None:
        import episode_selection
        try:
            episode_selection.item_binding(item)
            declared_hash = entry.get('hash') or entry.get('info_hash')
            if declared_hash and str(declared_hash).lower() != item.get('info_hash'):
                return 0
            selected = episode_selection.match_proven_file(
                item['episode_file_proof'], entry, item, require_id=False)
            return selected['size'] if selected else 0
        except (ValueError, TypeError, KeyError):
            return 0
    files = entry.get("files") or []
    is_episode = (item.get("media_type") == "series"
                  or item.get("season") is not None
                  or item.get("episode") is not None)

    selected = None
    file_id = item.get("file_id")
    if files and file_id is not None:
        selected = next(
            (candidate for candidate in files
             if str(candidate.get("id")) == str(file_id)),
            None,
        )

    if selected is None and files and is_episode:
        season = item.get("season")
        episode = item.get("episode")
        if season is not None and episode is not None:
            selected = _pick_episode_file(files, int(season), int(episode),
                                          imdb_id=item.get("imdb_id"))

    if selected is None and files and not is_episode:
        selected = _pick_main_movie_file(files)

    if selected is not None:
        try:
            return max(0, int(selected.get("size") or 0))
        except (TypeError, ValueError):
            return 0

    if is_episode:
        return 0
    try:
        return max(0, int(entry.get("size") or 0))
    except (TypeError, ValueError):
        return 0


def _clean_torrent_name(name: str) -> str:
    """Strip site prefixes and Cyrillic blocks from a raw torrent name."""
    s = _SITE_PREFIX_RE.sub('', name).strip()
    s = _CYRILLIC_PREFIX_RE.sub('', s).strip()
    # Also strip anything left in leading square brackets
    s = re.sub(r'^\[[^\]]*\]\s*', '', s).strip()
    return s or name  # fall back to original if everything got stripped


def _clean(s: str) -> str:
    return re.sub(r'[._]', ' ', s).strip()


def _strip_junk(s: str) -> str:
    return _JUNK_RE.sub('', s).strip(' .-_ ')


def _safe(s: str) -> str:
    return _SAFE_RE.sub('', s).strip().rstrip('([{ -')


def _title_before_season(name: str) -> str:
    """Show title from a pack name such as "South.Park.S21.1080p.WEB-DL"."""
    s = re.split(r'\b(?:S\d{1,4}|Season\s*\d{1,4}|Series\s*\d{1,4})\b', _clean(name),
                 maxsplit=1, flags=re.IGNORECASE)[0]
    return _safe(_strip_junk(s).strip())


def _parse_info(torrent_name: str, file_name: str) -> dict | None:
    """Extract title/year/season/episode from torrent and file names."""
    torrent_name = _clean_torrent_name(torrent_name)
    # TorBox names pack files "<pack folder>/<file>", sometimes several folders
    # deep. The text before SxxEyy in that whole path carries the folder along,
    # so every file of "South.Park.S21.1080p/South.Park.S21E01.mkv" landed in
    # a second show folder "South Park S21". Read the file's own name first,
    # then its folders (innermost first), then the torrent name.
    parts = [_clean_torrent_name(p) for p in re.split(r'[\\/]', file_name) if p.strip()]
    file_base = re.sub(r'\.[a-zA-Z0-9]{2,5}$', '', parts[-1]) if parts else ''

    # Episode: try file name first (most reliable for season packs). "01x03"
    # only counts in the file's own path, so a movie's release name can't
    # turn it into an episode.
    sources = [(p, True) for p in [file_base, *parts[-2::-1]]] + [(torrent_name, False)]
    for raw, in_file in sources:
        source = _clean(raw)
        ep_m = _EP_RE.search(source) or (_EP_ALT_RE.search(source) if in_file else None)
        if ep_m:
            season = int(ep_m.group(1))
            episode = int(ep_m.group(2))
            title = (_safe(_strip_junk(source[:ep_m.start()]).strip())
                     or _title_before_season(torrent_name))
            return {'type': 'episode', 'title': title or 'Unknown', 'season': season, 'episode': episode}

    # A season-only name describes a pack, not a movie. Preserve file-first
    # episode parsing above, and require a title before the season marker.
    for source in (_clean(torrent_name), _clean(file_base)):
        season_m = _SEASON_RE.search(source) or _SEASON_WORD_RE.search(source)
        if season_m:
            title = _safe(_strip_junk(source[:season_m.start()]).strip())
            if title:
                return {"type": "series", "title": title, "season": int(season_m.group(1))}

    # Movie: find year
    for source in (_clean(torrent_name), _clean(file_base)):
        yr_m = _YEAR_RE.search(source)
        if yr_m:
            year = int(yr_m.group(1))
            title = _safe(_strip_junk(source[:yr_m.start()]).strip())
            return {'type': 'movie', 'title': title or 'Unknown', 'year': year}

    # Fallback: cleaned torrent name as untitled movie
    title = _safe(_strip_junk(_clean(torrent_name)).strip())
    return {'type': 'movie', 'title': title} if title else None


def _strm_path(info: dict) -> Path:
    media = Path(MEDIA_PATH)
    if info['type'] == 'movie':
        year = info.get('year')
        folder = f"{info['title']} ({year})" if year else info['title']
        return media / 'movies' / folder / f"{folder}.strm"
    title = info['title']
    s, e = info['season'], info['episode']
    return media / 'series' / title / f"Season {s:02d}" / f"{title} S{s:02d}E{e:02d}.strm"


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (delta-seconds form) into seconds.

    TorBox sends an integer number of seconds; the rarer HTTP-date form is not
    worth parsing here, so anything non-numeric returns None and the caller
    falls back to its normal backoff.
    """
    if not value:
        return None
    try:
        secs = float(value.strip())
    except (TypeError, ValueError):
        return None
    return secs if secs >= 0 else None


# TorBox enforces an account-wide requestdl rate limit (429 with a Retry-After,
# observed as high as ~130s) and also throws transient 5xx storms on the same
# endpoint. Interactive playback must still fail fast (a user is waiting and
# ffmpeg times out), so _requestdl_get keeps its small Retry-After cap. But the
# background loops (preload, probe) have nobody waiting, and hammering through a
# 429 cooldown or a 5xx storm just keeps the endpoint saturated and starves the
# interactive plays that share it. So _requestdl_get records a cooldown here on
# any 429 or 5xx and the background loops back off for its duration.
_torbox_throttle_lock = threading.Lock()
_torbox_throttle_until = {"ts": 0.0}   # monotonic deadline; preload pauses until then


def _note_torbox_throttle(retry_after_sec: float | None) -> None:
    """Record a TorBox cooldown window (429 or 5xx). Observational: this does not
    change the interactive requestdl retry behavior, it only gates the background
    loops, which consult _preload_throttled_for() before each requestdl."""
    cap = cfg.PRELOAD_BREAKER_MAX_COOLDOWN_SEC
    if cap <= 0 or not retry_after_sec or retry_after_sec <= 0:
        return
    deadline = time.monotonic() + min(float(retry_after_sec), float(cap))
    with _torbox_throttle_lock:
        if deadline > _torbox_throttle_until["ts"]:
            _torbox_throttle_until["ts"] = deadline


def _preload_throttled_for() -> float:
    """Seconds left in the current TorBox throttle window, or 0.0 if clear."""
    with _torbox_throttle_lock:
        return max(0.0, _torbox_throttle_until["ts"] - time.monotonic())


def _requestdl_get(url: str, params: dict, label: str) -> str | None:
    """GET a TorBox requestdl endpoint, retrying transient failures.

    TorBox's requestdl intermittently returns HTTP 5xx (usually 500) or 429
    (rate-limit) and recovers within seconds (the same token then succeeds). A
    single attempt surfaces to Jellyfin as a fatal player error (mycelium 404)
    and trips the catbox fail-cooldown, so we retry 5xx, 429 and network/timeout
    errors with a short linear backoff (honoring Retry-After on a 429). The
    other 4xx (auth / gone / bad request) are deterministic and fail
    immediately. The happy path adds no latency (returns on attempt 1).
    """
    attempts = max(1, cfg.REQUESTDL_RETRIES)
    last = "no response"
    for attempt in range(1, attempts + 1):
        retry_after = None
        try:
            resp = req_lib.get(url, params=params, timeout=15)
            # 429 is transient like 5xx, so retry it. Every other 4xx is a hard
            # failure (raise_for_status below) and is never retried.
            if resp.status_code != 429 and resp.status_code < 500:
                resp.raise_for_status()
                data = resp.json() or {}
                return data.get("data") or None
            last = f"HTTP {resp.status_code}"
            if resp.status_code == 429:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                # A 429 without a usable Retry-After still means we are over the
                # account limit, so fall back to the default cooldown rather than
                # leaving the background loops un-throttled.
                _note_torbox_throttle(
                    retry_after if retry_after is not None
                    else cfg.PRELOAD_BREAKER_DEFAULT_COOLDOWN_SEC)
            elif resp.status_code >= 500:
                # 5xx is not a rate-limit signal, but pushing more requestdl into
                # a TorBox 5xx storm keeps it saturated. Back the background loops
                # off for the default window; interactive callers do not consult
                # the throttle, so a live play still retries immediately below.
                _note_torbox_throttle(cfg.PRELOAD_BREAKER_DEFAULT_COOLDOWN_SEC)
        except req_lib.HTTPError as exc:
            log.warning("%s: %s", label, exc)
            return None
        except req_lib.RequestException as exc:
            last = str(exc)
        if attempt < attempts:
            delay = (cfg.REQUESTDL_BACKOFF_MS / 1000.0) * attempt
            if retry_after is not None:
                delay = max(delay, min(retry_after, float(cfg.REQUESTDL_RETRY_AFTER_CAP_SEC)))
            log.info("%s transient (%s); retry %d/%d in %.1fs",
                     label, last, attempt, attempts - 1, delay)
            time.sleep(delay)
    log.warning("%s failed after %d attempt(s): %s", label, attempts, last)
    return None


# requestdl single-flight: on a first play Jellyfin fires several ffmpeg probes
# at the same file at once. Without coalescing, each calls TorBox requestdl for
# the same (torrent, file) simultaneously and the burst trips a 429. This lets
# only the first caller per key hit TorBox; the rest wait and reuse its result
# (a CDN URL, or None on failure, so a failed burst is one failure, not N).
class _SFCall:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: str | None = None
        self.error: BaseException | None = None


_requestdl_sf_lock = threading.Lock()
_requestdl_sf: dict[str, _SFCall] = {}


def _requestdl_single_flight(key: str, fn) -> str | None:
    with _requestdl_sf_lock:
        call = _requestdl_sf.get(key)
        leader = call is None
        if leader:
            call = _SFCall()
            _requestdl_sf[key] = call
    if not leader:
        # Bound the wait so a dead leader cannot pin a follower forever; on
        # timeout the follower degrades to its own direct call.
        budget = float(max(1, cfg.REQUESTDL_RETRIES)) * 20.0 + 5.0
        if call.event.wait(timeout=budget):
            if call.error is not None:
                raise call.error
            return call.result
        return fn()
    try:
        call.result = fn()
        return call.result
    except BaseException as exc:
        call.error = exc
        raise
    finally:
        with _requestdl_sf_lock:
            _requestdl_sf.pop(key, None)
        call.event.set()


def _get_stream_url(torrent_id: int, file_id: int) -> str | None:
    torbox_base_url = settings.get("TORBOX_BASE_URL", _TORBOX_BASE_URL_DEFAULT)
    url = f"{torbox_base_url.rstrip('/')}/torrents/requestdl"
    params = {
        "token": settings.get("TORBOX_API_KEY", ""),
        "torrent_id": torrent_id,
        "file_id": file_id,
        "zip_link": "false",
    }
    return _requestdl_single_flight(
        f"t:{torrent_id}:{file_id}",
        lambda: _requestdl_get(url, params, f"requestdl torrent={torrent_id} file={file_id}"),
    )


def _get_usenet_stream_url(usenet_id: int, file_id: int) -> str | None:
    """Resolve a TorBox usenet download to a CDN URL.

    Mirrors _get_stream_url but hits /usenet/requestdl with usenet_id instead
    of torrent_id."""
    url = f"{settings.get('TORBOX_BASE_URL', _TORBOX_BASE_URL_DEFAULT).rstrip('/')}/usenet/requestdl"
    params = {
        "token": settings.get("TORBOX_API_KEY", ""),
        "usenet_id": usenet_id,
        "file_id": file_id,
        "zip_link": "false",
    }
    return _requestdl_single_flight(
        f"u:{usenet_id}:{file_id}",
        lambda: _requestdl_get(url, params, f"usenet requestdl usenet={usenet_id} file={file_id}"),
    )


def _extract_year(name: str) -> int | None:
    # Prefer the LAST year-like token. Release names are "Title ... <ReleaseYear>
    # <quality>", so a year embedded in the title ("Blade Runner 2049", "2012",
    # "1917") must not be mistaken for the release year (first-match did exactly
    # that, baking wrong-year folders that never match in Plex).
    ms = _YEAR_RE.findall(name or "")
    return int(ms[-1]) if ms else None


# ── Jellyfin: NFO en mapbeheer ────────────────────────────────────────────────
# NFO sidecars, canonieke mapnamen, IMDB-titelherstel.
# Alles hier raakt uitsluitend Jellyfin; Plex Spore stubs blijven onaangetast.

def _fileinfo_xml(quality: str | None,
                   audio_tracks: list[dict] | None = None,
                   sub_tracks: list[dict] | None = None) -> str:
    """Return a <fileinfo><streamdetails> XML block for Plex/Kodi NFO files.

    Plex reads this to determine codec and make Direct Play / transcode decisions
    without having to probe the actual file. Without this, Video=None and Plex
    refuses to play .strm files (error 4294967283).

    quality: '2160p', '1080p', '720p', or None (defaults to 1080p).
    audio_tracks / sub_tracks: real tracks from CDN probe; falls back to defaults.
    """
    q = (quality or "").lower()
    if "2160" in q or "4k" in q or "uhd" in q:
        v_codec, v_w, v_h = "hevc", 3840, 2160
    elif "720" in q:
        v_codec, v_w, v_h = "h264", 1280, 720
    else:
        v_codec, v_w, v_h = "h264", 1920, 1080

    video_xml = (
        "      <video>\n"
        f"        <codec>{v_codec}</codec>\n"
        f"        <width>{v_w}</width>\n"
        f"        <height>{v_h}</height>\n"
        "      </video>\n"
    )

    audio_xml = ""
    if audio_tracks:
        for at in audio_tracks:
            codec   = (at.get("codec") or at.get("codec_name") or "eac3").lower()
            ch      = int(at.get("channels") or 6)
            lang    = ((at.get("tags") or {}).get("language") or at.get("language") or "und")[:3]
            audio_xml += (
                "      <audio>\n"
                f"        <codec>{codec}</codec>\n"
                f"        <channels>{ch}</channels>\n"
                f"        <language>{lang}</language>\n"
                "      </audio>\n"
            )
    else:
        audio_xml = (
            "      <audio>\n"
            "        <codec>eac3</codec>\n"
            "        <channels>6</channels>\n"
            "        <language>und</language>\n"
            "      </audio>\n"
        )

    sub_xml = ""
    for st in (sub_tracks or []):
        lang = ((st.get("tags") or {}).get("language") or st.get("language") or "und")[:3]
        sub_xml += (
            "      <subtitle>\n"
            f"        <language>{lang}</language>\n"
            "      </subtitle>\n"
        )

    return (
        "  <fileinfo>\n"
        "    <streamdetails>\n"
        f"{video_xml}"
        f"{audio_xml}"
        f"{sub_xml}"
        "    </streamdetails>\n"
        "  </fileinfo>\n"
    )


_SEASON_DIR_RE = re.compile(r"^Season\s+\d+$", re.IGNORECASE)


def _tvshow_title(show_title: str | None, show_folder: Path) -> str:
    """Show name for a tvshow.nfo: the caller's title, else the show folder's name.

    Never the folder an episode .strm sits in. That folder is "Season NN", and
    Jellyfin takes a show's name from its tvshow.nfo, so every show whose NFO
    was named after it was listed as "Season 01"."""
    for candidate in (_base_series_title(show_title), show_folder.name):
        if (candidate and not _SEASON_DIR_RE.match(candidate)
                and not _looks_like_placeholder_title(candidate)):
            return candidate
    return show_folder.name


def _write_nfo(strm_path: Path, imdb_id: str | None, tmdb_id: int | None = None,
               media_type: str = "movie", nfo_path: Path | None = None,
               quality: str | None = None, show_title: str | None = None) -> None:
    """Write a Kodi/Jellyfin/Plex NFO sidecar. nfo_path overrides the default
    (strm_path.with_suffix('.nfo')) so callers can write tvshow.nfo anywhere.
    Includes <fileinfo><streamdetails> so Plex knows the codec for Direct Play.
    show_title names the show in a tvshow.nfo; without it the folder holding
    the tvshow.nfo does."""
    if not imdb_id and not tmdb_id:
        return
    nfo_path = nfo_path or strm_path.with_suffix(".nfo")
    if nfo_path.exists():
        return
    m = _YEAR_RE.search(strm_path.parent.name)
    year = int(m.group(1)) if m else None
    title = _YEAR_RE.sub("", strm_path.parent.name).replace("()", "").strip() if m else strm_path.parent.name

    fileinfo = _fileinfo_xml(quality)

    # Title comes from the on-disk folder name, which originates in torrent
    # release titles. Treat as untrusted: escape every interpolation so a
    # release like `<title>&` cannot break the NFO XML for Jellyfin/Kodi/Plex.
    safe_title = _xml_escape(title)
    safe_imdb  = _xml_escape(imdb_id) if imdb_id else None
    safe_tmdb  = _xml_escape(str(tmdb_id)) if tmdb_id else None

    uid_tags = ""
    if safe_imdb:
        uid_tags += f'  <uniqueid type="imdb" default="true">{safe_imdb}</uniqueid>\n'
    if safe_tmdb:
        uid_tags += f'  <uniqueid type="tmdb">{safe_tmdb}</uniqueid>\n'

    if media_type == "movie":
        year_tag = f"\n  <year>{year}</year>" if year else ""
        content = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f"<movie>\n  <title>{safe_title}</title>{year_tag}\n{uid_tags}{fileinfo}</movie>\n"
        )
    elif media_type == "episode":
        # Per-episode NFO: Plex uses this to read <fileinfo> codec data for .strm playback
        # Season/episode numbers are encoded in the filename (SxxExx); we just need fileinfo
        content = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f"<episodedetails>\n{uid_tags}{fileinfo}</episodedetails>\n"
        )
    else:
        # tvshow.nfo - no fileinfo needed (Plex reads episode NFOs for codec info).
        # strm_path is usually an episode, whose folder is "Season NN".
        safe_show = _xml_escape(_tvshow_title(show_title, nfo_path.parent))
        content = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f"<tvshow>\n  <title>{safe_show}</title>\n{uid_tags}</tvshow>\n"
        )
    try:
        atomic_write_text(nfo_path, content)
        log.info("Wrote NFO: %s", nfo_path)
    except Exception as exc:
        log.warning("Could not write NFO %s: %s", nfo_path, exc)


def update_nfo_streamdetails(strm_path: Path, quality: str | None,
                              audio_tracks: list[dict], sub_tracks: list[dict]) -> bool:
    """Update or add <fileinfo><streamdetails> in an existing NFO with real track info.

    Called after CDN probe so Plex gets accurate codec, language, and channel info.
    Rewrites the <fileinfo> block in-place; preserves all other NFO content.
    Returns True if the NFO was updated.
    """
    nfo_path = strm_path.with_suffix(".nfo")
    if not nfo_path.exists():
        return False
    try:
        text = nfo_path.read_text(encoding="utf-8")
        new_fileinfo = _fileinfo_xml(quality, audio_tracks, sub_tracks)
        # Remove existing <fileinfo>...</fileinfo> block if present
        import re as _re
        text = _re.sub(r'\s*<fileinfo>.*?</fileinfo>\s*', '\n', text,
                       flags=_re.DOTALL)
        # Insert before closing tag (</movie>, </tvshow>, </episodedetails>)
        text = _re.sub(r'(</(?:movie|tvshow|episodedetails)>)',
                       f"{new_fileinfo}\\1", text)
        nfo_path.write_text(text, encoding="utf-8")
        log.debug("NFO streamdetails updated: %s", nfo_path.name)
        return True
    except Exception as exc:
        log.warning("Could not update NFO streamdetails %s: %s", nfo_path, exc)
        return False


def backfill_nfo_streamdetails() -> dict:
    """Add/update <fileinfo> in all existing NFO files that lack codec info.

    For items with probed spore_tracks: uses real audio/sub data.
    For unprobed items: uses quality-based defaults (hevc/h264, EAC3 6ch).
    Safe to run multiple times; skips items without a strm_path.
    """
    items = db.get_all_virtual_items()
    updated = skipped = errors = 0
    for item in items:
        strm_path_str = item.get("strm_path")
        if not strm_path_str:
            skipped += 1
            continue
        strm_path = Path(strm_path_str)
        if not strm_path.exists():
            skipped += 1
            continue
        try:
            quality = item.get("quality")
            tracks = db.load_spore_tracks(item["token"]) or {}
            audio  = tracks.get("audio") or []
            subs   = tracks.get("subs") or []
            if update_nfo_streamdetails(strm_path, quality, audio, subs):
                updated += 1
            else:
                skipped += 1
        except Exception as exc:
            log.warning("backfill_nfo: error for %s: %s", strm_path_str, exc)
            errors += 1
    log.info("backfill_nfo_streamdetails: updated=%d skipped=%d errors=%d",
             updated, skipped, errors)
    return {"updated": updated, "skipped": skipped, "errors": errors}


def _movie_folder_name(title: str, year: str | int | None,
                       imdb_id: str | None = None) -> str:
    """Build a Plex movie folder name, adding an ID hint when needed.

    A title can contain a different four-digit year, such as
    ``Breakdown 1975`` released in 2025. Plex may interpret the title's number
    as the release year even when the canonical year is present in parentheses.
    In that narrow case, include Plex's external-ID match hint so the scanner
    does not create a local, unmatched item.
    """
    safe = _safe(title)
    year_text = str(year).strip() if year else ""
    folder = f"{safe} ({year_text})" if year_text else safe
    embedded_years = _YEAR_RE.findall(safe)
    if (year_text and imdb_id
            and any(candidate != year_text for candidate in embedded_years)):
        return f"{folder} {{imdb-{imdb_id}}}"
    return folder


def _canonical_movie_folder(imdb_id: str, fallback_title: str | None = None,
                             fallback_year: int | None = None) -> str:
    """Return the canonical 'Title (Year)' folder name from TMDB for this imdb_id.
    Falls back to fallback_title/year if TMDB lookup fails."""
    import time as _time
    import tmdb as _tmdb
    # Retry on transient TMDB failures (network blips / empty responses) BEFORE
    # falling back: a bad fallback year gets baked into the folder permanently and
    # then never matches in Plex. Only give up after real attempts.
    for _attempt in range(3):
        try:
            results = _tmdb._get(f"/find/{imdb_id}",
                                 params={"external_source": "imdb_id"}) or {}
            hits = results.get("movie_results") or []
            if hits and hits[0].get("title"):
                year = (hits[0].get("release_date") or "")[:4]
                return _movie_folder_name(hits[0]["title"], year, imdb_id)
        except Exception as exc:
            log.debug("_canonical_movie_folder TMDB lookup failed for %s (attempt %d): %s",
                      imdb_id, _attempt + 1, exc)
        _time.sleep(0.5 * (_attempt + 1))
    if fallback_title:
        safe = _safe(fallback_title)
        # Strip a trailing "(YYYY)" already in the fallback title so we never emit a
        # double-year folder like "Articulo 53 (1937) (1937)".
        safe = re.sub(r"\s*\((?:19|20)\d{2}\)\s*$", "", safe)
        return _movie_folder_name(safe, fallback_year, imdb_id)
    return ""


_PLACEHOLDER_TITLE_RE = re.compile(r"^(tt\d{6,10}|tmdb[:_\- ]?\d+)$", re.IGNORECASE)
_SERIES_EPISODE_SUFFIX_RE = re.compile(
    r"\s+S\d{1,2}E\d{1,3}(?:\s.*)?$", re.IGNORECASE,
)


def _looks_like_placeholder_title(title: str | None) -> bool:
    """True when the title is not a real show name but an id placeholder
    (a raw IMDB id like 'tt10231312', or 'tmdb:97727'), or empty. These leak in
    from request paths that never resolved the human title (webhook without a
    subject, /ui/submit passing the imdb id, retry-queue replays, etc.)."""
    if not title or not title.strip():
        return True
    return bool(_PLACEHOLDER_TITLE_RE.match(title.strip()))


def _base_series_title(title: str | None) -> str:
    """Remove a trailing episode label accidentally stored as a show title."""
    return _SERIES_EPISODE_SUFFIX_RE.sub("", (title or "").strip()).strip()


def _series_folder_imdb(folder: Path) -> str | None:
    """Return a series folder's confirmed IMDb identity, when present."""
    nfo = folder / "tvshow.nfo"
    if not nfo.is_file():
        return None
    try:
        text = nfo.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = re.search(
        r"<uniqueid[^>]*type=['\"]imdb['\"][^>]*>(tt\d+)</uniqueid>",
        text,
        re.IGNORECASE,
    )
    return match.group(1) if match else None


def _series_namesakes(hit: dict) -> set[str] | None:
    """First-air years of other TMDB shows with exactly this show's name.

    None when the name is unique (or the search fails, which keeps the plain
    folder name the library used before)."""
    name = hit.get("name") or ""
    try:
        import tmdb as _tmdb
        data = _tmdb._get("/search/tv", params={"query": name}) or {}
    except Exception:
        return None
    wanted = _norm_title(name)
    years = {
        str(row.get("first_air_date") or "")[:4]
        for row in data.get("results") or []
        if row.get("id") != hit.get("id") and _norm_title(row.get("name") or "") == wanted
    }
    return years or None


def _canonical_series_folder(imdb_id: str | None,
                              fallback_title: str | None = None) -> str:
    """Return the canonical show-folder name from TMDB for this imdb_id (TV).

    Mirrors _canonical_movie_folder so series get a real, matchable folder name
    instead of an id placeholder. Falls back to fallback_title if the TMDB
    lookup fails or imdb_id is missing."""
    if imdb_id:
        existing_folder = _find_series_folder_by_imdb(imdb_id)
        if existing_folder:
            return existing_folder.name
        try:
            import tmdb as _tmdb
            results = _tmdb._get(f"/find/{imdb_id}",
                                 params={"external_source": "imdb_id"}) or {}
            hits = results.get("tv_results") or []
            if hits and hits[0].get("name"):
                title = _safe(hits[0]["name"])
                year = str(hits[0].get("first_air_date") or "")[:4]
                existing = Path(MEDIA_PATH) / "series" / title
                existing_imdb = _series_folder_imdb(existing)
                if existing_imdb and existing_imdb != imdb_id:
                    suffix = year if re.fullmatch(r"\d{4}", year) else imdb_id
                    return _safe(f"{title} ({suffix})")
                if existing.is_dir():
                    # This show's folder already exists under the plain name;
                    # renaming it is out of scope here (Plex keeps its match).
                    return title
                namesakes = _series_namesakes(hits[0])
                if namesakes is not None:
                    # Another show has this exact name ("The Office" US/UK,
                    # "The Tribe" 1999/2021): a bare folder lets Plex guess the
                    # newest one. Add the year, and the IMDb hint when a
                    # namesake premiered the same year.
                    if not re.fullmatch(r"\d{4}", year):
                        return _safe(f"{title} {{imdb-{imdb_id}}}")
                    folder = f"{title} ({year})"
                    if year in namesakes:
                        folder = f"{folder} {{imdb-{imdb_id}}}"
                    return _safe(folder)
                return title
        except Exception as exc:
            log.debug("_canonical_series_folder TMDB lookup failed for %s: %s", imdb_id, exc)
    return _safe(fallback_title) if fallback_title else ""


def fix_imdb_titles() -> dict:
    """Find requests whose title is still a raw IMDB code (e.g. tt0096697), fetch the
    real title from TMDB, rename the folder on disk, and update the DB + strm paths."""
    import re as _re
    import tmdb as _tmdb

    _IMDB_PAT = _re.compile(r'^tt\d{6,10}$')
    fixed: list[dict] = []
    failed: list[dict] = []

    with db._connect() as conn:
        rows = conn.execute(
            "SELECT imdb_id, title, media_type FROM requests WHERE title LIKE 'tt%'"
        ).fetchall()
    candidates = [dict(r) for r in rows if _IMDB_PAT.match(r['title'] or '')]

    for row in candidates:
        imdb_id   = row['imdb_id']
        old_title = row['title']
        mtype     = row['media_type']   # 'movie' or 'series'
        kind      = 'movie' if mtype == 'movie' else 'tv'

        try:
            data    = _tmdb._get(f"/find/{imdb_id}", params={"external_source": "imdb_id"}) or {}
            key     = 'movie_results' if kind == 'movie' else 'tv_results'
            results = data.get(key) or []
            if not results:
                failed.append({'imdb_id': imdb_id, 'reason': 'TMDB: no results'})
                continue

            hit       = results[0]
            new_title = hit.get('title') if kind == 'movie' else hit.get('name')
            year      = (hit.get('release_date') or hit.get('first_air_date') or '')[:4]
            if not new_title:
                failed.append({'imdb_id': imdb_id, 'reason': 'TMDB: empty title'})
                continue

            new_safe   = _safe(new_title)
            new_folder = f"{new_safe} ({year})" if year else new_safe
            subdir     = 'movies' if mtype == 'movie' else 'series'
            media_root = Path(MEDIA_PATH)

            # Derive current folder from the first matching strm_path in virtual_items
            with db._connect() as conn:
                vi = conn.execute(
                    "SELECT strm_path FROM virtual_items WHERE imdb_id=? AND strm_path IS NOT NULL LIMIT 1",
                    (imdb_id,)
                ).fetchone()
            old_folder_path = None
            if vi and vi['strm_path']:
                parts = Path(vi['strm_path'].replace('\\', '/')).parts
                # strm_path looks like /data/media/series/tt0096697/Season 1/...
                # find the index of subdir
                for idx, p in enumerate(parts):
                    if p == subdir and idx + 1 < len(parts):
                        candidate = media_root / subdir / parts[idx + 1]
                        if candidate.exists():
                            old_folder_path = candidate
                        break

            new_folder_path = media_root / subdir / new_folder

            # Update DB
            with db._connect() as conn:
                conn.execute("UPDATE requests SET title=? WHERE imdb_id=?", (new_title, imdb_id))
                conn.execute("UPDATE virtual_items SET title=? WHERE imdb_id=?", (new_title, imdb_id))
                conn.commit()

            # Rename folder + update strm paths
            renamed = False
            if old_folder_path and old_folder_path != new_folder_path:
                if new_folder_path.exists():
                    # Merge: move contents into existing folder
                    for child in old_folder_path.rglob('*'):
                        if child.is_file():
                            dest = new_folder_path / child.relative_to(old_folder_path)
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            child.rename(dest)
                    old_folder_path.rmdir() if not any(old_folder_path.iterdir()) else None
                else:
                    old_folder_path.rename(new_folder_path)
                db.rename_virtual_item_paths(str(old_folder_path), str(new_folder_path))
                renamed = True

            fixed.append({'imdb_id': imdb_id, 'old': old_title, 'new': new_title,
                          'year': year, 'renamed': renamed})
            log.info("fix_imdb_titles: %s -> %s (renamed=%s)", old_title, new_title, renamed)

        except Exception as exc:
            log.warning("fix_imdb_titles: failed for %s: %s", imdb_id, exc)
            failed.append({'imdb_id': imdb_id, 'reason': str(exc)})

    return {'fixed': fixed, 'failed': failed,
            'total': len(candidates), 'fixed_count': len(fixed)}


def _find_movie_folder_by_imdb(imdb_id: str) -> Path | None:
    """Return an existing movie folder for this imdb_id via virtual_items DB, or None."""
    items = db.get_virtual_items_by_imdb(imdb_id, media_type="movie")
    for item in items:
        strm_path = item.get("strm_path")
        if strm_path:
            p = Path(strm_path).parent
            if p.exists():
                return p
    return None


def _find_series_folder_by_imdb(imdb_id: str) -> Path | None:
    """Return an existing series folder for this IMDb identity, when present."""
    items = db.get_virtual_items_by_imdb(imdb_id, media_type="series")
    for item in items:
        strm_path = item.get("strm_path")
        if not strm_path:
            continue
        path = Path(strm_path)
        folder = path.parent.parent if re.match(r"^Season \d+$", path.parent.name) else path.parent
        if folder.exists() and _base_series_title(folder.name) == folder.name:
            return folder
    return None


_preload_semaphore = threading.Semaphore(max(1, cfg.PRELOAD_CONCURRENCY))  # max concurrent preload threads
_preload_in_flight: set[str] = set()
_preload_lock = threading.Lock()
_preload_add_lock = threading.Lock()          # gate around add_magnet to respect rate limit
_preload_state = {"last_add": 0.0}            # mutable so no global keyword needed
_PRELOAD_MIN_INTERVAL = 7.0                   # seconds between add_magnet calls (~8/min, limit is 10/min)

# Pace the preload CDN-cache requestdl calls so the loop never stampedes TorBox
# into a sustained 429. Serializes to one requestdl per interval across all
# preload threads. Interactive playback does not use this gate. See config.py.
_preload_requestdl_lock = threading.Lock()
_preload_requestdl_state = {"last": 0.0}


def _preload_requestdl_pace() -> None:
    iv = cfg.PRELOAD_REQUESTDL_MIN_INTERVAL_SEC
    if iv <= 0:
        return
    with _preload_requestdl_lock:
        elapsed = time.monotonic() - _preload_requestdl_state["last"]
        if elapsed < iv:
            time.sleep(iv - elapsed)
        _preload_requestdl_state["last"] = time.monotonic()


# ── Catbox: CDN URL cache ─────────────────────────────────────────────────────
# TorBox CDN URL ophalen en opslaan. Gedeeld door Jellyfin en Spore.

def _proved_preload_file(item: dict, ready: dict, files: list) -> dict | None:
    """A background probe uses the same exact-file proof as playback."""
    import episode_selection
    try:
        episode_selection.item_binding(item)
        if str(ready.get('hash') or ready.get('info_hash') or '').lower() != item.get('info_hash'):
            return None
        return episode_selection.match_proven_file(item['episode_file_proof'], {'files': files}, item)
    except (ValueError, TypeError, KeyError):
        return None


def _cache_cdn_url(info_hash: str, ready_item: dict, title: str) -> None:
    """Fetch CDN URLs for ALL tokens with this hash and update catbox URL cache + Spore stubs.

    Movies: one token, picks largest video file.
    Season packs: N episode tokens sharing the same hash, each gets its own file via SxxExx match.
    """
    try:
        import catbox as _catbox
        torrent_id = ready_item.get("id")
        files = ready_item.get("files") or []
        if not torrent_id:
            return
        if not files:
            # TorBox sometimes omits the files list; force a fresh lookup
            fresh = torbox_mod.find_by_hash(info_hash, force_refresh=True)
            if fresh:
                ready_item = fresh
                files = fresh.get("files") or []
                torrent_id = fresh.get("id") or torrent_id
        if not files or not torrent_id:
            log.debug("Preload: no files for %s, CDN cache skipped", title)
            return

        all_items = db.get_virtual_items_by_hash(info_hash)
        if not all_items:
            return

        cached_count = 0
        for vi in all_items:
            token   = vi.get("token")
            season  = vi.get("season")
            episode = vi.get("episode")
            if not token:
                continue
            if vi.get('episode_file_proof') is not None:
                import episode_selection
                f = _proved_preload_file(vi, ready_item, files)
                if f is None:
                    continue
                file_id = f['id']
            elif season is not None and episode is not None:
                # Episode in a season pack: find the specific file by SxxExx
                f = _pick_episode_file(files, season, episode, imdb_id=vi.get("imdb_id"))
                if not f:
                    log.debug("Preload: no file match S%02dE%02d for %s", season, episode, title)
                    continue
                file_id = f.get("id")
            else:
                # Movie (or single-file torrent): pick the main video file
                main = _pick_main_movie_file(files)
                file_id = (main or files[0]).get("id")

            throttled = _preload_throttled_for()
            if throttled > 0:
                log.info("Preload: TorBox throttled %.0fs, backing off %s (%d/%d cached)",
                         throttled, title, cached_count, len(all_items))
                break
            _preload_requestdl_pace()
            cdn_url = _get_stream_url(torrent_id, file_id)
            if not cdn_url:
                continue
            binding_kwargs = ({'proof_binding': episode_selection.item_binding(vi)}
                              if vi.get('episode_file_proof') is not None else {})
            import spore_metadata
            try:
                with spore_metadata.guarded_release(token, spore_metadata.release_identity(vi)):
                    if _catbox.cache_url(token, cdn_url, **binding_kwargs) is False:
                        continue
            except ValueError:
                continue
            _preload_spore(cdn_url, token, expected_release=spore_metadata.release_identity(vi))
            cached_count += 1

        log.info("Preload: %s CDN URLs cached (%d/%d tokens)", title, cached_count, len(all_items))
    except Exception as exc:
        log.debug("Preload: CDN cache skipped for %s: %s", title, exc)


_TRUEHD_CODECS   = frozenset({"truehd", "mlp"})
_SAFE_AUDIO_CODECS = frozenset({
    "eac3", "ac3", "aac", "dts", "flac", "mp3", "opus", "vorbis",
    "pcm_s16le", "pcm_s24le", "pcm_s32le",
})


# ── Plex Spore: audio-voorkeur helpers ────────────────────────────────────────
# Selectie van veilig decodeerbaar audiotrack en .minfo sidecar beheer.
# Raakt ALLEEN Plex .minfo bestanden; geen Jellyfin .strm bestanden.

def _preferred_audio_index(audio_streams: list[dict]) -> int:
    """Return 0-based audio stream index to prefer for FFmpeg -map 0:a:N.

    Selection priority:
    1. Prefer an English-language track when one exists. Many foreign scene
       releases put a non-English dub first while the stub still advertises
       a single "English" track, so the default 0:a:0 plays the wrong
       language and the viewer cannot switch (only one track is exposed).
    2. Among English tracks, avoid TrueHD/MLP when a decode-safe English
       track is present.
    3. With no English track, keep the original behaviour: if the first
       track is TrueHD/MLP and a decode-safe fallback exists, return that
       fallback, else return 0.

    TrueHD decode often fails mid-stream on CDN files due to missing major-sync
    frames after seeks, causing HLS transcoding (Android/Shield) to stall.
    """
    if not audio_streams:
        return 0

    def _lang(s: dict) -> str:
        return ((s.get("tags") or {}).get("language") or "").lower()

    def _codec(s: dict) -> str:
        return (s.get("codec_name") or "").lower()

    eng = [i for i, s in enumerate(audio_streams) if _lang(s).startswith("eng")]
    if eng:
        safe_eng = [i for i in eng if _codec(audio_streams[i]) not in _TRUEHD_CODECS]
        return safe_eng[0] if safe_eng else eng[0]

    first_codec = _codec(audio_streams[0])
    if first_codec not in _TRUEHD_CODECS:
        return 0
    for i, s in enumerate(audio_streams[1:], 1):
        if _codec(s) in _SAFE_AUDIO_CODECS:
            return i
    return 0


def update_minfo_preferred_audio(token: str, audio_index: int) -> None:
    """Deprecated: strip any stale preferred_audio= line from the .minfo.

    The old '-map 0:a:0' wrapper remap this drove is incompatible with Plex's
    EAE-only EAC3 decoder: it injected a non-existent plain 'eac3' decoder with
    no -eae_prefix, which kills the transcode ("Conversion failed"). Audio
    preference is now expressed by marking the preferred track as the MKV
    default in the stub itself (make_stub_mkv default_audio_idx), which Plex
    honours natively and which also lets the viewer switch tracks. This helper
    now only removes any leftover preferred_audio= line so the dead remap path
    can never fire. audio_index is kept for call-site compatibility.
    """
    import spore_metadata
    spore_metadata.assert_current(token)
    item = db.get_virtual_item(token)
    if not item or not item.get("strm_path"):
        return
    strm_path  = Path(item["strm_path"])
    minfo_path = _spore_stub_dir(strm_path) / (strm_path.stem + ".minfo")
    if not minfo_path.exists():
        return
    try:
        lines = minfo_path.read_text(encoding="utf-8").splitlines()
        new_lines = [l for l in lines if not l.startswith("preferred_audio=")]
        if new_lines != lines:
            spore_metadata.assert_current(token)
            atomic_write_text(minfo_path, "\n".join(new_lines) + "\n")
            log.info("Spore: stripped deprecated preferred_audio from .minfo for token=%s", token)
    except Exception as exc:
        log.warning("Spore: could not update .minfo for token=%s: %s", token, exc)


def _preload_spore(cdn_url: str, token: str, build_fsh: bool = True,
                   expected_release: tuple | None = None) -> None:
    """Serialize probe publication with release swaps; reject a queued old release."""
    import spore_metadata
    try:
        with spore_metadata.guarded_release(token, expected_release):
            _preload_spore_locked(cdn_url, token, build_fsh)
    except ValueError:
        log.info('Preload: release changed before probe for token=%s', token)


def _preload_spore_locked(cdn_url: str, token: str, build_fsh: bool = True) -> None:
    """Probe CDN tracks and optionally build fast-start cache for a Plex stub.

    build_fsh=True  -- full preload path: build .fsh cache + ffprobe (used on first play / preload)
    build_fsh=False -- lightweight probe only: ffprobe without downloading 32MB (used for bulk backfill)
    """
    if not settings.get("SPORE_ENABLED", cfg.SPORE_ENABLED):
        return
    try:
        import json as _json, subprocess as _sp
        # Skip probe if already done (preferred_audio detection included)
        existing = db.load_spore_tracks(token)
        if existing and "preferred_audio_idx" in existing:
            return

        v_extra_hex = ""
        if build_fsh:
            import mp4_faststart
            ok = mp4_faststart.build_and_cache(cdn_url, token)
            if not ok:
                return
            # Extract CodecPrivate from the cached .fsh moov (no -show_data needed)
            cp = mp4_faststart.extract_codec_private(token)
            v_extra_hex = cp.hex() if cp else ""

        res = _sp.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", cdn_url],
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
        preferred_idx = _preferred_audio_index(audio)
        db.save_spore_tracks(token, {
            "audio": audio, "subs": subs, "duration_s": dur,
            "video_extradata_hex": v_extra_hex,
            "video_codec": v_codec,
            "preferred_audio_idx": preferred_idx,
        })
        update_stub_from_probe(token, audio, subs, duration_s=dur or None,
                               video_codec=v_codec,
                               video_extradata_hex=v_extra_hex)
        if preferred_idx > 0:
            update_minfo_preferred_audio(token, preferred_idx)
            log.info("Preload: preferred_audio=%d for token=%s (TrueHD -> fallback)",
                     preferred_idx, token)
        log.info("Preload: spore probe done token=%s dur=%.0fs subs=%d fsh=%s",
                 token, dur, len(subs), build_fsh)
    except Exception as exc:
        log.debug("Preload: spore probe failed token=%s: %s", token, exc)


def _preload_torrent(info_hash: str, magnet: str, title: str) -> None:
    """Add torrent to TorBox in the background, wait until ready, then
    fetch and cache the CDN URL so first play is instant.

    Deduplication: only one thread per info_hash runs at a time.
    Concurrency cap: at most 3 preloads run simultaneously (_preload_semaphore).
    Rate gate: at least _PRELOAD_MIN_INTERVAL seconds between consecutive
    add_magnet calls so we stay well under TorBox's 10/min limit. This is
    critical when adding a series without season packs -- 20 episodes spawn
    20 threads but they drip-feed add_magnet one at a time."""
    with _preload_lock:
        if info_hash in _preload_in_flight:
            log.debug("Preload: %s already in flight, skipping", title)
            return
        _preload_in_flight.add(info_hash)
    with _preload_semaphore:
        try:
            existing = torbox_mod.find_by_hash(info_hash)
            if existing and torbox_mod._is_ready(existing):
                log.debug("Preload: %s already ready in TorBox", title)
                ready = existing
            else:
                if not existing:
                    # Rate gate: enforce minimum interval between add_magnet calls
                    with _preload_add_lock:
                        elapsed = time.time() - _preload_state["last_add"]
                        if elapsed < _PRELOAD_MIN_INTERVAL:
                            time.sleep(_PRELOAD_MIN_INTERVAL - elapsed)
                        _preload_state["last_add"] = time.time()
                    torbox_mod.add_magnet(magnet, reason="preload")
                ready = torbox_mod.wait_until_ready(info_hash, timeout=600)
            if not ready:
                log.debug("Preload: %s not ready within timeout", title)
                return
            _cache_cdn_url(info_hash, ready, title)
        except Exception as exc:
            log.debug("Preload: skipped %s: %s", title, exc)
        finally:
            with _preload_lock:
                _preload_in_flight.discard(info_hash)


# =============================================================================
# CATBOX / LAZY STRM  --  RAAKT BEIDE SYSTEMEN
# create_lazy_*_strm schrijft zowel Jellyfin .strm als Plex .minfo + stub MKV.
# Wijzigingen hier kunnen ZOWEL Jellyfin als Plex breken. Na aanpassing:
#   - test Jellyfin: controleer of .strm aangemaakt wordt in MEDIA_PATH
#   - test Plex: controleer of .mkv + .minfo aangemaakt worden in SPORE_MEDIA_PATH
# =============================================================================

def create_lazy_movie_strm(info_hash: str, magnet: str, title: str,
                            year: int | None, imdb_id: str | None = None,
                            tmdb_id: int | None = None, quality: str | None = None,
                            source: str | None = None, size_gb: float | None = None,
                            protocol: str = "torrent", nzb_url: str | None = None,
                            usenet_id: int | None = None) -> bool:
    """Write a Catbox virtual movie .strm WITHOUT adding the torrent to TorBox.
    createtorrent is deferred until first playback (see catbox.materialize).
    Atomically writes .nfo, poster.jpg, fanart.jpg, and requests subtitles.
    Returns True if a new .strm was written."""
    import catbox

    # imdb_id is leading: check if a virtual_item already exists for this movie
    # (regardless of whether the .strm is present on disk right now).
    if imdb_id:
        existing_items = db.get_virtual_items_by_imdb(imdb_id, media_type="movie")
        if existing_items:
            log.info("create_lazy_movie_strm: virtual_item for %s already exists  -  skipping",
                     imdb_id)
            return False
        existing = _find_movie_folder_by_imdb(imdb_id)
        if existing:
            log.info("create_lazy_movie_strm: folder for %s already exists (%s)  -  skipping",
                     imdb_id, existing.name)
            return False
        folder = _canonical_movie_folder(imdb_id, fallback_title=title, fallback_year=year)
    else:
        folder = _safe(f"{title} ({year})") if year else _safe(title)

    if not folder:
        return False
    path = Path(MEDIA_PATH) / "movies" / folder / f"{folder}.strm"
    if path.exists():
        return False
    token = catbox.register(
        info_hash=(info_hash or "").lower(),
        magnet=magnet,
        title=folder,
        media_type="movie",
        torbox_id=None,
        file_id=None,
        strm_path=str(path),
        imdb_id=imdb_id,
        quality=quality,
        source=source,
        size_gb=size_gb,
        year=year,
        protocol=protocol,
        nzb_url=nzb_url,
        usenet_id=usenet_id,
    )
    written = _write_strm(path, catbox.proxy_url(token), imdb_id=imdb_id)
    if not written:
        # Don't leave a virtual_item row with no backing .strm - it would
        # permanently block retries via the "already exists" guard above.
        db.delete_virtual_item(token)
        return False
    if written:
        _write_spore_stubs(path, token, folder, quality, size_gb)
        if imdb_id or tmdb_id:
            _write_nfo(path, imdb_id, tmdb_id, quality=quality)
        if imdb_id:
            try:
                import nfo_generator
                nfo_generator.fetch_images_for_folder(path.parent, imdb_id, "movie")
            except Exception as exc:
                log.debug("Image fetch skipped for %s: %s", folder, exc)
            try:
                import subtitles
                subtitles.fetch_for(path, imdb_id, "movie")
            except Exception as exc:
                log.debug("Subtitle fetch skipped for %s: %s", folder, exc)
        # Preload only makes sense for torrents (push cached magnet to TorBox
        # so first-play is instant). Usenet items are already downloading by
        # the time we get here (we eager-submitted in _lazy_register_movie).
        if (protocol == "torrent" and
                settings.get("CATBOX_PRELOAD", cfg.CATBOX_PRELOAD)
                and info_hash and magnet):
            threading.Thread(
                target=_preload_torrent,
                args=(info_hash, magnet, folder),
                daemon=True,
            ).start()
    return written


def create_lazy_episode_strm(info_hash: str, magnet: str, title: str,
                               season: int, episode: int,
                               imdb_id: str | None = None,
                               quality: str | None = None,
                               source: str | None = None,
                               size_gb: float | None = None,
                               preload_first: bool = False,
                               protocol: str = "torrent",
                               nzb_url: str | None = None,
                               usenet_id: int | None = None,
                               episode_file_proof: dict | None = None) -> bool:
    """Write a Catbox virtual episode .strm WITHOUT adding to TorBox.
    For season packs: multiple episodes share the same info_hash/magnet;
    catbox.materialize picks the right file by SxxExx at playback time.
    Atomically writes tvshow.nfo and series poster/fanart on first episode.
    Returns True if a new .strm was written."""
    import catbox
    # Resolve a real show name when the caller passed an id placeholder
    # (raw imdb id, "tmdb:NNN", empty). Otherwise the folder/NFO get named after
    # the placeholder and Plex stores the show as an unmatched "TmdbNNNNN".
    # Movies already do this via _canonical_movie_folder.
    title = _base_series_title(title)
    show_title = title  # the caller's name for the show, before folder resolution
    if imdb_id or _looks_like_placeholder_title(title):
        resolved = _canonical_series_folder(imdb_id, fallback_title=title)
        if resolved:
            title = resolved
    safe_title = _safe(title)
    if not safe_title:
        return False
    # DB-level dedup guard: the path check below only catches the case where
    # the .strm already lives at the exact same computed path. If the title
    # was sanitized differently since the episode was first registered (folder
    # rename, title fix, etc.) that check misses it and we'd register a second
    # token for the same episode. Checking imdb_id+season+episode catches that.
    if imdb_id:
        # A per-season number on a season TMDB numbers by a running count
        # (Naruto Shippuden S02E01 is TMDB S02E33) would sit beside the
        # absolute copy as a duplicate.
        import episode_scheme
        episode = episode_scheme.tmdb_episode_number(imdb_id, season, episode)
    proof_kwargs = {}
    if episode_file_proof is not None:
        import episode_selection
        proof = episode_selection.validate_proof(episode_file_proof)
        if (proof['info_hash'] != info_hash.lower() or proof['imdb_id'] != imdb_id
                or proof['season'] != season or proof['episode'] != episode
                or protocol != 'torrent'):
            return False
        proof_kwargs['episode_file_proof'] = proof
    if imdb_id and db.get_virtual_item_by_episode(imdb_id, season, episode):
        return False
    season_dir = f"Season {season:02d}"
    ep_name = f"{safe_title} S{season:02d}E{episode:02d}"
    path = Path(MEDIA_PATH) / "series" / safe_title / season_dir / f"{ep_name}.strm"
    if path.exists():
        return False
    token = catbox.register(
        info_hash=(info_hash or "").lower(),
        magnet=magnet,
        title=ep_name,
        media_type="series",
        torbox_id=None,
        file_id=None,
        strm_path=str(path),
        imdb_id=imdb_id,
        quality=quality,
        source=source,
        size_gb=size_gb,
        season=season,
        episode=episode,
        protocol=protocol,
        nzb_url=nzb_url,
        usenet_id=usenet_id,
        **proof_kwargs,
    )
    written = _write_strm(path, catbox.proxy_url(token), imdb_id=imdb_id)
    if not written:
        # Don't leave a virtual_item row with no backing .strm - it would
        # permanently block retries via the imdb_id+season+episode guard above.
        db.delete_virtual_item(token)
        return False
    if written:
        _write_spore_stubs(path, token, ep_name, quality, size_gb)
        if imdb_id:
            series_root = path.parent.parent
            tvshow_nfo = series_root / "tvshow.nfo"
            if not tvshow_nfo.exists():
                _write_nfo(path, imdb_id, nfo_path=tvshow_nfo, media_type="series",
                           show_title=show_title)
            # Per-episode NFO with codec info so Plex can make playback decisions
            _write_nfo(path, imdb_id, media_type="episode", quality=quality)
            try:
                import nfo_generator
                nfo_generator.fetch_images_for_folder(series_root, imdb_id, "tv")
            except Exception as exc:
                log.debug("Image fetch skipped for %s: %s", safe_title, exc)
        if (preload_first and protocol == "torrent" and
                settings.get("CATBOX_PRELOAD", cfg.CATBOX_PRELOAD)
                and info_hash and magnet):
            threading.Thread(
                target=_preload_torrent,
                args=(info_hash, magnet, ep_name),
                daemon=True,
            ).start()
    return written


def _norm_title(s: str) -> str:
    """Normalize a folder/title string for fuzzy duplicate detection.
    Strips year in parens, leading articles, punctuation, and lowercases."""
    s = re.sub(r'\(\d{4}\)', '', s)           # remove (year)
    s = re.sub(r'^(the|a|an)\s+', '', s, flags=re.IGNORECASE)  # strip leading article
    return re.sub(r'[^a-z0-9]', '', s.lower())  # alphanumeric only


# =============================================================================
# PLEX SPORE: stub MKV generatie
# Alleen Plex-gerelateerde code. Jellyfin .strm bestanden worden hier NIET
# aangeraakt. EBML bytes, .mkv stubs, .minfo sidecars, stub-update na probe.
# =============================================================================

def _ebml_vint(n: int) -> bytes:
    """Encode n as EBML variable-length integer (used for element sizes)."""
    if n < 0x7F:
        return bytes([0x80 | n])
    if n < 0x3FFF:
        return bytes([0x40 | (n >> 8), n & 0xFF])
    if n < 0x1FFFFF:
        return bytes([0x20 | (n >> 16), (n >> 8) & 0xFF, n & 0xFF])
    return bytes([0x10 | (n >> 24), (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF])


def _ebml_uint(n: int) -> bytes:
    """Encode unsigned integer in minimum bytes."""
    if n == 0:
        return b'\x00'
    result = []
    while n > 0:
        result.append(n & 0xFF)
        n >>= 8
    return bytes(reversed(result))


def _ebml_el(id_bytes: bytes, data: bytes) -> bytes:
    """Build an EBML element: raw ID bytes + VINT(size) + data."""
    return id_bytes + _ebml_vint(len(data)) + data


def _codec_id_for_quality(quality: str | None) -> str:
    """Return MKV CodecID string based on quality hint.
    4K content is virtually always HEVC; 1080p/720p defaults to H.264.
    Used only as a fallback when the real probed codec is unknown."""
    if quality:
        q = quality.lower()
        if '2160' in q or '4k' in q or 'uhd' in q:
            return 'V_MPEGH/ISO/HEVC'
    return 'V_MPEG4/ISO/AVC'


# Maps an ffprobe codec_name to the MKV CodecID written into the Spore stub
# video track. The stub codec MUST match the real CDN file: Plex builds its
# decode and bitstream pipeline from the stub, so a wrong codec (for example AVC
# declared for an HEVC file) makes the transcoder read invalid NAL units and the
# playback session dies (Plex web error s3014 / s3015).
_FFCODEC_TO_MKV_VIDEO: dict[str, str] = {
    "hevc":       "V_MPEGH/ISO/HEVC",
    "h265":       "V_MPEGH/ISO/HEVC",
    "h264":       "V_MPEG4/ISO/AVC",
    "avc":        "V_MPEG4/ISO/AVC",
    "av1":        "V_AV1",
    "vp9":        "V_VP9",
    "vp8":        "V_VP8",
    "mpeg2video": "V_MPEG2",
    "mpeg4":      "V_MPEG4/ISO/ASP",
}


def _codec_id_for_video(codec_name: str | None, quality: str | None) -> str:
    """MKV CodecID from the probed ffprobe codec_name, falling back to the
    quality based guess when the codec is not yet probed or unrecognised."""
    if codec_name:
        cid = _FFCODEC_TO_MKV_VIDEO.get(codec_name.lower())
        if cid:
            return cid
    return _codec_id_for_quality(quality)


def _dn_from_magnet(magnet: str | None) -> str | None:
    """Extract the display name (dn=) from a magnet URI, URL-decoded.
    This is normally the full release name (e.g. 'Show S01 1080p x265 HEVC-PSA'),
    which lets us classify the real video codec before any CDN probe. Returns
    None for non-magnet sources (e.g. the magnet slot holds an NZB URL)."""
    if not magnet or "magnet:" not in magnet:
        return None
    try:
        from urllib.parse import parse_qs, urlsplit, unquote_plus
        dn = (parse_qs(urlsplit(magnet).query).get("dn") or [None])[0]
        return unquote_plus(dn) if dn else None
    except Exception:
        return None


# Release-name tokens that reliably reveal the real video codec. Checked at stub
# creation so a 1080p HEVC release is born with an HEVC stub instead of the AVC
# resolution default (which feeds HEVC into Plex's H.264 pipeline and kills the
# session with invalid NAL units, web error s3014 / s3015).
_RELEASE_CODEC_PATTERNS: tuple[tuple[str, str], ...] = (
    ("av1",  r"\bav1\b"),
    ("hevc", r"\b(?:x ?265|h\.?265|hevc)\b"),
    ("h264", r"\b(?:x ?264|h\.?264|avc)\b"),
)


def _codec_from_release_name(name: str | None) -> str | None:
    """Classify the video codec ('hevc' | 'h264' | 'av1') from a release name.
    Returns None when no codec token is present, so callers fall back to the
    quality based guess."""
    if not name:
        return None
    low = name.lower()
    for codec, pat in _RELEASE_CODEC_PATTERNS:
        if re.search(pat, low):
            return codec
    return None


_FFCODEC_TO_MKV_AUDIO: dict[str, str] = {
    "eac3":     "A_EAC3",
    "ac3":      "A_AC3",
    "truehd":   "A_TRUEHD",
    "mlp":      "A_TRUEHD",
    "dts":      "A_DTS",
    "aac":      "A_AAC",
    "opus":     "A_OPUS",
    "flac":     "A_FLAC",
    "mp3":      "A_MPEG/L3",
    "vorbis":   "A_VORBIS",
    "pcm_s16le": "A_PCM/INT/LIT",
    "pcm_s24le": "A_PCM/INT/LIT",
    "pcm_s32le": "A_PCM/INT/LIT",
}

_FFCODEC_TO_MKV_SUB: dict[str, str] = {
    "subrip":              "S_TEXT/UTF8",
    "ass":                 "S_TEXT/ASS",
    "ssa":                 "S_TEXT/ASS",
    "webvtt":              "S_TEXT/WEBVTT",
    "hdmv_pgs_subtitle":  "S_HDMV/PGS",
    "dvd_subtitle":        "S_VOBSUB",
    "mov_text":            "S_TEXT/UTF8",
}


def _ebml_audio_track_entry(track_num: int, codec_mkv: str, lang: str,
                             channels: int, sample_rate: float,
                             is_default: bool) -> bytes:
    lang_bytes = lang.encode("ascii", errors="replace")[:3].ljust(3)[:3]
    audio_el = (
        _ebml_el(b'\xB5', struct.pack('>f', sample_rate)) +
        _ebml_el(b'\x9F', _ebml_uint(channels))
    )
    body = (
        _ebml_el(b'\xD7', _ebml_uint(track_num)) +
        _ebml_el(b'\x73\xC5', _ebml_uint(track_num)) +
        _ebml_el(b'\x83', _ebml_uint(2)) +
        _ebml_el(b'\xB9', _ebml_uint(1)) +
        _ebml_el(b'\x88', _ebml_uint(1 if is_default else 0)) +
        _ebml_el(b'\x22\xB5\x9C', lang_bytes) +
        _ebml_el(b'\x86', codec_mkv.encode()) +
        _ebml_el(b'\xE1', audio_el)
    )
    return _ebml_el(b'\xAE', body)


def _ebml_subtitle_track_entry(track_num: int, codec_mkv: str, lang: str,
                                is_default: bool = False, is_forced: bool = False) -> bytes:
    lang_bytes = lang.encode("ascii", errors="replace")[:3].ljust(3)[:3]
    body = (
        _ebml_el(b'\xD7', _ebml_uint(track_num)) +
        _ebml_el(b'\x73\xC5', _ebml_uint(track_num)) +
        _ebml_el(b'\x83', _ebml_uint(0x11)) +
        _ebml_el(b'\xB9', _ebml_uint(1)) +
        _ebml_el(b'\x88', _ebml_uint(1 if is_default else 0)) +
        _ebml_el(b'\x55\xAA', _ebml_uint(1 if is_forced else 0)) +
        _ebml_el(b'\x22\xB5\x9C', lang_bytes) +
        _ebml_el(b'\x86', codec_mkv.encode())
    )
    return _ebml_el(b'\xAE', body)


def make_stub_mkv(title: str, quality: str | None = None,
                   duration_sec: float = 7200.0,
                   codec_id: str | None = None,
                   audio_tracks: list[dict] | None = None,
                   subtitle_tracks: list[dict] | None = None,
                   video_codec_private: bytes | None = None,
                   default_audio_idx: int = 0) -> bytes:
    """Generate a minimal valid MKV file for Plex scanning.

    audio_tracks: list of dicts with keys codec, language, channels, sample_rate.
    Written in CDN file order (so Plex -map 0:N references forward correctly);
    default_audio_idx marks which of them carries the MKV default flag, so Plex
    auto-selects e.g. the English track without reordering the streams.
    subtitle_tracks: list of dicts with keys codec, language.
    When audio_tracks is None, a PCM 16ch placeholder is used so Plex
    always invokes the transcoder (never direct-plays the stub).
    """
    width, height = 1920, 1080
    if quality:
        q = quality.lower()
        if '2160' in q or '4k' in q or 'uhd' in q:
            width, height = 3840, 2160
        elif '720' in q:
            width, height = 1280, 720
        elif '480' in q:
            width, height = 854, 480

    if codec_id is None:
        # Use quality-based codec so Direct Stream clients (Linux HTPC etc.) get
        # the matching codec from the CDN, preventing Plex from killing the session
        # for a video codec mismatch. VP8 caused such a mismatch: Plex negotiated
        # VP8 Direct Stream with the Linux client, but the CDN has HEVC/H264, so
        # Plex killed immediately.
        codec_id = _codec_id_for_quality(quality)

    # EBML header
    ebml_data = (
        _ebml_el(b'\x42\x86', _ebml_uint(1)) +       # EBMLVersion
        _ebml_el(b'\x42\xF7', _ebml_uint(1)) +       # EBMLReadVersion
        _ebml_el(b'\x42\xF2', _ebml_uint(4)) +       # EBMLMaxIDLength
        _ebml_el(b'\x42\xF3', _ebml_uint(8)) +       # EBMLMaxSizeLength
        _ebml_el(b'\x42\x82', b'matroska') +          # DocType
        _ebml_el(b'\x42\x87', _ebml_uint(4)) +       # DocTypeVersion
        _ebml_el(b'\x42\x85', _ebml_uint(2))          # DocTypeReadVersion
    )
    ebml_header = _ebml_el(b'\x1A\x45\xDF\xA3', ebml_data)

    # Segment Info
    info_data = (
        _ebml_el(b'\x2A\xD7\xB1', _ebml_uint(1_000_000)) +
        _ebml_el(b'\x44\x89', struct.pack('>d', duration_sec * 1000.0)) +
        _ebml_el(b'\x7B\xA9', title.encode('utf-8')) +
        _ebml_el(b'\x4D\x80', b'Mycelium Spore') +
        _ebml_el(b'\x57\x41', b'Mycelium Spore')
    )
    info_el = _ebml_el(b'\x15\x49\xA9\x66', info_data)

    # Video track
    # For 4K HEVC stubs with real codec private, declare HDR10 Colour metadata so
    # Plex can apply tone-mapping for SDR clients. Skipped for VP8 placeholder
    # stubs (HDR10 in a VP8 track is meaningless; the wrapper forces video copy so
    # the actual CDN HDR10 signal passes through untouched regardless).
    is_4k = (width >= 3840) and codec_id.startswith("V_MPEGH/ISO/HEVC")  # HDR10 only for HEVC 4K
    if is_4k:
        # MKV Colour element with BT.2020 + SMPTE ST 2084 PQ (HDR10)
        colour_data = (
            _ebml_el(b'\x55\xB1', _ebml_uint(9))  +   # MatrixCoefficients=9 BT.2020
            _ebml_el(b'\x55\xB2', _ebml_uint(10)) +   # BitsPerChannel=10
            _ebml_el(b'\x55\xB9', _ebml_uint(1))  +   # Range=1 broadcast
            _ebml_el(b'\x55\xBA', _ebml_uint(16)) +   # TransferCharacteristics=16 PQ
            _ebml_el(b'\x55\xBB', _ebml_uint(9))      # Primaries=9 BT.2020
        )
        colour_el = _ebml_el(b'\x55\xB0', colour_data)
    else:
        colour_el = b''

    video_data = (
        _ebml_el(b'\xB0', _ebml_uint(width)) +
        _ebml_el(b'\xBA', _ebml_uint(height)) +
        _ebml_el(b'\x54\xB0', _ebml_uint(width)) +
        _ebml_el(b'\x54\xBA', _ebml_uint(height)) +
        colour_el
    )
    video_track = _ebml_el(b'\xAE', (
        _ebml_el(b'\xD7', _ebml_uint(1)) +
        _ebml_el(b'\x73\xC5', _ebml_uint(1)) +
        _ebml_el(b'\x83', _ebml_uint(1)) +
        _ebml_el(b'\xB9', _ebml_uint(1)) +
        _ebml_el(b'\x88', _ebml_uint(1)) +
        _ebml_el(b'\x86', codec_id.encode()) +
        (_ebml_el(b'\x63\xA2', video_codec_private) if video_codec_private else b'') +
        _ebml_el(b'\xE0', video_data)
    ))

    tracks_data = video_track
    next_num = 2

    if audio_tracks:
        for i, at in enumerate(audio_tracks):
            mkv_codec = _FFCODEC_TO_MKV_AUDIO.get(
                (at.get("codec") or "").lower(), "A_EAC3"
            )
            tracks_data += _ebml_audio_track_entry(
                track_num=next_num,
                codec_mkv=mkv_codec,
                lang=(at.get("language") or "und")[:3],
                # Declared channel count is floored at 10: HDMI/eARC passthrough
                # tops out at 8ch, so >8 guarantees no client (Shield included)
                # can ever Direct Play the stub, regardless of the real CDN
                # track's actual channel count. The wrapper doesn't read this
                # value (maps by stream index), only Plex's direct-play check does.
                channels=max(int(at.get("channels") or 2), 10),
                sample_rate=float(at.get("sample_rate") or 48000),
                is_default=(i == default_audio_idx),
            )
            next_num += 1
    else:
        # EAC3 10ch placeholder: >8ch guarantees no client can Direct Play the
        # stub (HDMI/eARC passthrough max is 8ch), forcing the transcoder (and
        # our wrapper) to always be invoked. The wrapper forces video copy to
        # avoid the wasteful full re-encode this would otherwise trigger.
        tracks_data += _ebml_audio_track_entry(
            track_num=2, codec_mkv="A_EAC3", lang="und",
            channels=10, sample_rate=48000.0, is_default=True,
        )
        next_num = 3

    # Real subtitle tracks (subtitle_tracks) are intentionally NOT declared in
    # the stub anymore: Plex prefers a soft/text track (SRT) over image-based
    # PGS whenever both are available in the same language, which lets it pick
    # SRT and skip the burn-in requirement entirely, undoing the trick below.
    # Real subtitle metadata still lives in the DB (save_spore_tracks).
    #
    # Forced default PGS (image-based) subtitle track: no client soft-renders
    # PGS, so Plex must burn it into the video via a real transcode session,
    # guaranteeing the transcoder (and our wrapper) is invoked instead of
    # Direct Play. default+forced so Plex can't just ignore it in favor of a
    # (nonexistent, since we no longer declare one) text track. The wrapper
    # strips the burn-in filter and forces a plain video copy, so this costs
    # nothing extra once the wrapper takes over.
    tracks_data += _ebml_subtitle_track_entry(
        track_num=next_num, codec_mkv="S_HDMV/PGS", lang="und",
        is_default=True, is_forced=True,
    )
    next_num += 1

    tracks_el = _ebml_el(b'\x16\x54\xAE\x6B', tracks_data)

    # Minimal empty Cluster (Timecode=0, no frames).
    # Required so ffprobe / Plex scanner detect the video stream.
    cluster_data = _ebml_el(b'\xE7', _ebml_uint(0))   # Timecode = 0
    cluster_el   = _ebml_el(b'\x1F\x43\xB6\x75', cluster_data)

    # Segment with known size (header + tracks + cluster)
    segment_body = info_el + tracks_el + cluster_el
    segment = b'\x18\x53\x80\x67' + b'\x01\xFF\xFF\xFF\xFF\xFF\xFF\xFF' + segment_body

    return ebml_header + segment


def _spore_stub_dir(strm_path: Path) -> Path:
    """Return the Spore stub directory for a given .strm path.

    Mirrors the relative path under MEDIA_PATH into SPORE_MEDIA_PATH so that
    Plex can be pointed at a clean directory containing only .mkv stubs.
    Example: /data/media/movies/Foo/Foo.strm -> /data/plex-media/movies/Foo/
    """
    media_root = Path(MEDIA_PATH)
    spore_root = Path(SPORE_MEDIA_PATH)
    try:
        rel = strm_path.parent.relative_to(media_root)
        return spore_root / rel
    except ValueError:
        # strm_path is not under MEDIA_PATH (relative path or different prefix).
        # Try to preserve the movies/ or series/ subdir from the path components.
        parts = strm_path.parts
        for anchor in ("movies", "series"):
            if anchor in parts:
                idx = parts.index(anchor)
                return spore_root / Path(*parts[idx:-1])
        return spore_root / strm_path.parent.name


def _write_spore_stubs(strm_path: Path, token: str,
                        title: str, quality: str | None,
                        size_gb: float | None) -> None:
    """Write .mkv stub and .minfo sidecar into SPORE_MEDIA_PATH.

    Mirrors the media directory structure so Plex can be pointed at
    SPORE_MEDIA_PATH as a clean library root (no .strm files, no artwork).
    Jellyfin keeps using MEDIA_PATH with .strm files unchanged.
    """
    if not settings.get("SPORE_ENABLED", cfg.SPORE_ENABLED):
        return

    stub_dir   = _spore_stub_dir(strm_path)
    mkv_path   = stub_dir / (strm_path.stem + ".mkv")
    minfo_path = stub_dir / (strm_path.stem + ".minfo")

    if mkv_path.exists() and minfo_path.exists():
        return

    try:
        stub_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        log.warning("Spore: could not create stub dir %s: %s", stub_dir, exc)
        return

    # Write stub .mkv
    # Try to get a real duration from TMDB so Plex shows the correct runtime
    # without needing to probe the CDN file first. Audio/subtitle tracks are
    # still placeholder (EAC3 6ch) until the first Jellyfin play triggers
    # catbox materialization and CDN probe -- that's correct catbox behaviour.
    if not mkv_path.exists():
        try:
            duration_sec = 7200.0
            vi = None
            try:
                vi = db.get_virtual_item(token)
                imdb_id = vi.get("imdb_id") if vi else None
                if imdb_id:
                    import tmdb as _tmdb
                    season  = vi.get("season")
                    episode = vi.get("episode")
                    if season and episode:
                        dur = _tmdb.get_episode_runtime_sec(imdb_id, season, episode)
                    else:
                        dur = _tmdb.get_movie_runtime_sec(imdb_id)
                    if dur and dur > 60:
                        duration_sec = dur
                        log.debug("Spore: TMDB duration %.0fs for %s", duration_sec, title)
            except Exception as _e:
                log.debug("Spore: TMDB duration lookup failed for %s: %s", title, _e)

            # Born-correct codec: classify from the release name (magnet dn=) so an
            # HEVC release gets an HEVC stub up front instead of the AVC resolution
            # default. Falls back to the quality guess when the name is ambiguous.
            release_name = _dn_from_magnet((vi or {}).get("magnet"))
            video_codec  = _codec_from_release_name(release_name or title)
            codec_id     = _codec_id_for_video(video_codec, quality)

            stub = make_stub_mkv(title, quality, duration_sec=duration_sec,
                                  codec_id=codec_id)
            atomic_write_bytes(mkv_path, stub)
            log.debug("Spore: wrote stub MKV %s (%d bytes, quality=%s codec=%s dur=%.0fs)",
                      mkv_path.name, len(stub), quality or "?",
                      video_codec or "guess", duration_sec)
        except Exception as exc:
            log.warning("Spore: could not write stub MKV %s: %s", mkv_path, exc)
            return

    # Write .minfo (token + cdn_size)
    if not minfo_path.exists():
        try:
            size_bytes = int((size_gb or 0.0) * 1_000_000_000)
            atomic_write_text(minfo_path, f"token={token}\nsize={size_bytes}\n")
            log.debug("Spore: wrote .minfo %s (token=%s size=%d)",
                      minfo_path.name, token, size_bytes)
        except Exception as exc:
            log.warning("Spore: could not write .minfo %s: %s", minfo_path, exc)

    # Notify Plex so it scans AND matches the new episode/movie. The per-item add
    # path marks via _write_strm, but the bulk backfill (backfill_spore_stubs)
    # writes stubs with no preceding _write_strm -- without this the item lands in
    # Plex unmatched (guid=local://): no episode still, no description. mark() keys
    # off the .strm path under MEDIA_PATH and is debounced per-folder, so a whole
    # show's episodes coalesce into a single targeted show-folder scan.
    try:
        import media_servers
        media_servers.mark(strm_path)
    except Exception as exc:
        log.debug("Spore: Plex scan-notify failed for %s: %s", strm_path, exc)


def _delete_spore_stubs(strm_path: Path) -> None:
    """Remove .mkv stub and .minfo for a given .strm path (if they exist)."""
    stub_dir = _spore_stub_dir(strm_path)
    for ext in (".mkv", ".minfo"):
        stub = stub_dir / (strm_path.stem + ext)
        try:
            stub.unlink(missing_ok=True)
        except Exception as exc:
            log.warning("Spore: could not delete stub %s: %s", stub, exc)
    try:
        stub_dir.rmdir()
    except OSError:
        pass


def backfill_spore_stubs() -> dict:
    """Generate missing Spore stubs for all existing virtual_items.

    Safe to call multiple times - skips items that already have both
    .mkv and .minfo in SPORE_MEDIA_PATH.
    Returns {total, created, skipped, errors}.
    """
    items = db.get_all_virtual_items()
    total = len(items)
    created = skipped = errors = 0

    for item in items:
        strm_path_str = item.get("strm_path")
        if not strm_path_str:
            skipped += 1
            continue

        strm_path  = Path(strm_path_str)
        stub_dir   = _spore_stub_dir(strm_path)
        mkv_path   = stub_dir / (strm_path.stem + ".mkv")
        minfo_path = stub_dir / (strm_path.stem + ".minfo")

        if mkv_path.exists() and minfo_path.exists():
            skipped += 1
            continue

        try:
            _write_spore_stubs(
                strm_path,
                item["token"],
                item.get("title") or strm_path.stem,
                item.get("quality"),
                item.get("size_gb"),
            )
            created += 1
        except Exception as exc:
            log.warning("Spore backfill: failed for %s: %s", strm_path.name, exc)
            errors += 1

    log.info("Spore backfill: total=%d created=%d skipped=%d errors=%d",
             total, created, skipped, errors)
    return {"total": total, "created": created, "skipped": skipped, "errors": errors}


def regenerate_spore_stubs(token: str | None = None) -> dict:
    """Force-regenerate stub MKVs for all items (or a single token).

    Deletes and rewrites the .mkv stub so codec metadata is corrected.
    Does NOT touch .minfo files (token/size stay unchanged).
    Returns {total, regenerated, skipped, errors}.
    """
    if token:
        item = db.get_virtual_item(token)
        items = [item] if item else []
    else:
        items = db.get_all_virtual_items()

    total = len(items)
    regenerated = skipped = errors = 0

    for item in items:
        strm_path_str = item.get("strm_path")
        if not strm_path_str:
            skipped += 1
            continue

        strm_path = Path(strm_path_str)
        stub_dir  = _spore_stub_dir(strm_path)
        mkv_path  = stub_dir / (strm_path.stem + ".mkv")

        try:
            saved = db.load_spore_tracks(item["token"]) or {}
            # audio_tracks=None: always use TrueHD 8ch placeholder so Plex never
            # Direct Plays the stub. Real audio info is in the DB for metadata only.
            sub_tracks = [
                {"codec": s.get("codec_name", "subrip"),
                 "language": (s.get("tags") or {}).get("language", "und")[:3]}
                for s in saved.get("subs", [])
            ] or None
            dur = float(saved.get("duration_s") or 0) or 7200.0
            v_extra_hex = saved.get("video_extradata_hex") or ""
            try:
                v_extra = bytes.fromhex(v_extra_hex) if v_extra_hex else None
            except ValueError:
                log.debug("Spore regenerate: invalid extradata hex for %s, skipping", strm_path.name)
                v_extra = None
            codec_id = _codec_id_for_video(saved.get("video_codec"), item.get("quality"))
            stub = make_stub_mkv(
                item.get("title") or strm_path.stem,
                item.get("quality"),
                duration_sec=dur,
                codec_id=codec_id,
                audio_tracks=None,
                subtitle_tracks=sub_tracks,
                video_codec_private=v_extra,
            )
            stub_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(mkv_path, stub)
            log.info("Spore: regenerated stub %s (quality=%s subs=%d)",
                     mkv_path.name, item.get("quality") or "?", len(sub_tracks or []))
            regenerated += 1
        except Exception as exc:
            log.warning("Spore regenerate: failed for %s: %s", strm_path.name, exc)
            errors += 1

    log.info("Spore regenerate: total=%d regenerated=%d skipped=%d errors=%d",
             total, regenerated, skipped, errors)
    return {"total": total, "regenerated": regenerated, "skipped": skipped, "errors": errors}


def probe_pending_stubs() -> dict:
    """Background job: probe CDN files for Plex stubs that have no track info yet.

    Only probes items already present in TorBox library -- no torrents are added.
    This preserves the catbox lazy principle: TorBox is only touched when a user
    plays something in Jellyfin (catbox materialization) or CATBOX_PRELOAD runs.

    Duration is set via TMDB at stub creation time (_write_spore_stubs), so no
    probe is needed just for runtime. This job fills in real audio/sub tracks
    for items that happen to still be cached in TorBox (e.g. recently played).

    Uses build_fsh=False: just ffprobe, no 32MB download per file.
    Fast-start cache is built on first actual Plex play.
    """
    if not settings.get("SPORE_ENABLED", cfg.SPORE_ENABLED):
        return {"skipped": "SPORE_ENABLED=false"}

    import playback_guard
    if playback_guard.defer("probe_pending_stubs"):
        return {"skipped": "plex_playback_active"}

    import catbox as _catbox

    probe_batch = max(1, int(os.environ.get("SPORE_PROBE_BATCH", "250") or "250"))
    items = db.get_unprobed_spore_items(limit=probe_batch)
    if not items:
        log.debug("Probe pending: nothing to do")
        return {"probed": 0, "skipped": 0, "queued_preload": 0, "errors": 0}

    log.info("Probe pending: processing a bounded batch of %d stubs without track info", len(items))

    # Group by info_hash to avoid duplicate TorBox API lookups
    by_hash: dict[str, list[dict]] = {}
    for item in items:
        h = (item.get("info_hash") or "").lower()
        if h:
            by_hash.setdefault(h, []).append(item)

    probed = skipped = errors = 0

    for info_hash, hash_items in by_hash.items():
        if playback_guard.defer("probe_pending_stubs"):
            break
        try:
            ready = torbox_mod.find_by_hash(info_hash)
            if not ready or not torbox_mod._is_ready(ready):
                skipped += len(hash_items)
                continue

            torrent_id = ready.get("id")
            files = ready.get("files") or []
            if not files or not torrent_id:
                fresh = torbox_mod.find_by_hash(info_hash, force_refresh=True)
                if fresh:
                    ready = fresh
                    files = fresh.get("files") or []
                    torrent_id = fresh.get("id") or torrent_id
            if not files or not torrent_id:
                skipped += len(hash_items)
                continue

            for vi in hash_items:
                token   = vi.get("token")
                season  = vi.get("season")
                episode = vi.get("episode")
                if not token:
                    skipped += 1
                    continue
                if db.load_spore_tracks(token):   # probed in the meantime
                    skipped += 1
                    continue

                if vi.get('episode_file_proof') is not None:
                    import episode_selection
                    f = _proved_preload_file(vi, ready, files)
                    if f is None:
                        skipped += 1
                        continue
                    file_id = f['id']
                elif season is not None and episode is not None:
                    f = _pick_episode_file(files, season, episode,
                                           imdb_id=vi.get("imdb_id"))
                    if not f:
                        log.debug("Probe pending: no file for S%02dE%02d token=%s",
                                  season, episode, token)
                        skipped += 1
                        continue
                    file_id = f.get("id")
                else:
                    main = _pick_main_movie_file(files)
                    file_id = (main or files[0]).get("id")

                throttled = _preload_throttled_for()
                if throttled > 0:
                    log.info("Probe pending: TorBox throttled %.0fs, stopping pass early "
                             "(probed=%d skipped=%d errors=%d)",
                             throttled, probed, skipped, errors)
                    return {"probed": probed, "skipped": skipped, "errors": errors}
                _preload_requestdl_pace()
                cdn_url = _get_stream_url(torrent_id, file_id)
                if not cdn_url:
                    skipped += 1
                    continue

                binding_kwargs = ({'proof_binding': episode_selection.item_binding(vi)}
                                  if vi.get('episode_file_proof') is not None else {})
                import spore_metadata
                try:
                    with spore_metadata.guarded_release(token, spore_metadata.release_identity(vi)):
                        if _catbox.cache_url(token, cdn_url, **binding_kwargs) is False:
                            skipped += 1
                            continue
                except ValueError:
                    skipped += 1
                    continue
                _preload_spore(cdn_url, token, build_fsh=False,
                               expected_release=spore_metadata.release_identity(vi))
                probed += 1

        except Exception as exc:
            log.warning("Probe pending: error for hash %s: %s", info_hash, exc)
            errors += len(hash_items)

    log.info("Probe pending done: probed=%d skipped=%d errors=%d",
             probed, skipped, errors)
    return {"probed": probed, "skipped": skipped, "errors": errors}


def update_stub_from_probe(token: str, audio_streams: list[dict],
                            subtitle_streams: list[dict],
                            duration_s: float | None = None,
                            video_codec: str | None = None,
                            video_extradata_hex: str | None = None) -> bool:
    """Rewrite the stub MKV for token with real audio and subtitle tracks from ffprobe.

    Called after build_and_cache() completes so subsequent Plex analyses show
    the correct track layout (enabling audio switching and subtitle selection).
    Returns True if the stub was updated.
    """
    import spore_metadata
    spore_metadata.assert_current(token)
    item = db.get_virtual_item(token)
    if not item:
        return False
    strm_path_str = item.get("strm_path")
    if not strm_path_str:
        return False

    strm_path = Path(strm_path_str)
    mkv_path  = _spore_stub_dir(strm_path) / (strm_path.stem + ".mkv")
    if not mkv_path.parent.exists():
        return False

    # Write real audio tracks so Plex shows the correct languages and the user
    # can switch between e.g. Dutch / English / Italian in the Plex UI.
    # Stream order matches the CDN file order, so Plex's -map 0:N references
    # are correctly forwarded to the CDN file by the transcoder wrapper.
    audio_tracks = [
        {
            "codec":       (s.get("codec_name") or "eac3").lower(),
            "language":    (s.get("tags") or {}).get("language", "und")[:3],
            "channels":    s.get("channels") or 2,
            "sample_rate": int(s.get("sample_rate") or 48000),
        }
        for s in audio_streams
    ] or None

    # Mark the preferred (English when present) audio track as the MKV default
    # so Plex auto-selects it. Streams stay in CDN order so the wrapper's
    # -map 0:N forwarding to the real file stays correct; only the default flag
    # moves. Viewers can still switch to any other track in the Plex UI.
    default_idx = _preferred_audio_index(audio_streams) if audio_streams else 0

    subtitle_tracks = [
        {
            "codec":    s.get("codec_name", "subrip"),
            "language": (s.get("tags") or {}).get("language", "und")[:3],
        }
        for s in subtitle_streams
    ]

    # Write cdn_audio_codec / cdn_video_codec to .minfo so the transcoder wrapper
    # can inject a native (non-EAE) decoder hint, and so the real codecs are
    # visible for diagnosis without re-probing.
    cdn_codec  = (audio_streams[0].get("codec_name") or "").lower() if audio_streams else ""
    cdn_vcodec = (video_codec or "").lower()
    if cdn_codec or cdn_vcodec:
        minfo_path = mkv_path.parent / (strm_path.stem + ".minfo")
        try:
            if minfo_path.exists():
                lines = minfo_path.read_text(encoding="utf-8").splitlines()
                lines = [l for l in lines
                         if not l.startswith("cdn_audio_codec=")
                         and not l.startswith("cdn_video_codec=")]
                if cdn_codec:
                    lines.append(f"cdn_audio_codec={cdn_codec}")
                if cdn_vcodec:
                    lines.append(f"cdn_video_codec={cdn_vcodec}")
                spore_metadata.assert_current(token)
                atomic_write_text(minfo_path, "\n".join(lines) + "\n")
                log.info("Spore: cdn_audio_codec=%s cdn_video_codec=%s saved to .minfo for token=%s",
                         cdn_codec or "?", cdn_vcodec or "?", token)
        except Exception as exc:
            log.warning("Spore: could not write codec info to .minfo for token=%s: %s", token, exc)

    # Derive the real video CodecID from the probe so the stub matches the CDN
    # file. A mismatch (AVC stub for an HEVC file) makes Plex feed HEVC into an
    # H.264 pipeline, producing invalid NAL units and a killed transcode session.
    codec_id = _codec_id_for_video(video_codec, item.get("quality"))

    # Detect a codec flip versus the stub Plex last scanned. Plex caches the codec
    # at scan time, so when the probe corrects an AVC-guess stub to HEVC we must
    # ask Plex to re-analyze or it keeps feeding HEVC into an H.264 pipeline.
    codec_changed = False
    try:
        if mkv_path.exists():
            codec_changed = codec_id.encode("ascii") not in mkv_path.read_bytes()
    except Exception:
        codec_changed = False

    v_priv = None
    if video_extradata_hex:
        try:
            v_priv = bytes.fromhex(video_extradata_hex)
        except ValueError:
            v_priv = None

    try:
        stub = make_stub_mkv(
            item.get("title") or strm_path.stem,
            item.get("quality"),
            duration_sec=duration_s or 7200.0,
            codec_id=codec_id,
            audio_tracks=audio_tracks,
            subtitle_tracks=subtitle_tracks or None,
            video_codec_private=v_priv,
            default_audio_idx=default_idx,
        )
        spore_metadata.assert_current(token)
        atomic_write_bytes(mkv_path, stub)
        log.info(
            "Spore: updated stub for token=%s with %d audio + %d subs",
            token, len(audio_streams), len(subtitle_tracks),
        )
        if codec_changed:
            try:
                import media_servers
                spore_metadata.assert_current(token)
                media_servers.request_reanalyze(strm_path)
                if (video_codec or "").lower() in _FFCODEC_TO_MKV_VIDEO:
                    # Otherwise the stub holds a guess, which Plex could never match.
                    import plex_format
                    plex_format.notice(token, video_codec)
                log.info("Spore: codec corrected to %s for token=%s; queued Plex re-analyze",
                         video_codec or "?", token)
            except Exception as _ms_exc:
                log.debug("Spore: re-analyze enqueue failed for token=%s: %s", token, _ms_exc)
        # Also update the NFO sidecar so Plex sees the real codec / language info
        # This applies to both stub MKV library and .strm library
        try:
            quality = item.get("quality")
            spore_metadata.assert_current(token)
            update_nfo_streamdetails(strm_path, quality,
                                     audio_tracks or [], subtitle_tracks or [])
        except Exception as _nfo_exc:
            log.debug("Spore: NFO update failed for token=%s: %s", token, _nfo_exc)
        return True
    except Exception as exc:
        log.warning("Spore: stub update failed for token=%s: %s", token, exc)
        return False


# =============================================================================
# JELLYFIN .strm  --  batch write / repair / cleanup
# Alles hieronder schrijft of herstelt Jellyfin .strm bestanden.
# Plex Spore stubs (.mkv / .minfo) worden hier NIET aangeraakt.
# =============================================================================

def _write_strm(path: Path, url: str, imdb_id: str | None = None) -> bool:
    """Write .strm file only if it doesn't exist. Returns True if a new file was written."""
    if path.exists():
        return False
    # Fuzzy duplicate check: skip if any existing sibling folder normalizes to the same title.
    # Catches "The Minecraft Movie (2025)" vs "Minecraft Movie The (2025)", case differences, etc.
    # For movies path.parent is the title folder directly under movies/. For
    # episodes path.parent is a "Season NN" folder, so the title folder (and
    # its siblings under series/) is one level further up.
    if re.match(r"^Season \d+$", path.parent.name):
        title_folder = path.parent.parent
    else:
        title_folder = path.parent
    parent = title_folder.parent  # movies/ or series/
    norm = _norm_title(title_folder.name)
    target_year = _YEAR_RE.search(title_folder.name)
    if parent.is_dir():
        for existing in parent.iterdir():
            if existing.is_dir() and existing != title_folder and _norm_title(existing.name) == norm:
                if any(existing.glob("*.strm")) or any(existing.rglob("*.strm")):
                    existing_year = _YEAR_RE.search(existing.name)
                    if (target_year and existing_year and
                            target_year.group(1) != existing_year.group(1)):
                        continue
                    if imdb_id:
                        existing_imdb = _series_folder_imdb(existing)
                        if existing_imdb and existing_imdb != imdb_id:
                            continue
                    log.info("Skipping duplicate strm %s  -  already have %s", title_folder.name, existing.name)
                    return False
    try:
        atomic_write_text(path, url)
        log.info("Created .strm: %s", path)
        try:
            import media_servers
            media_servers.mark(path)
        except Exception:
            pass
        return True
    except Exception as exc:
        log.warning("Could not write %s: %s", path, exc)
        return False


def _resolve_url(item: dict, file_id: int, file_name: str, info: dict, media_type: str,
                 strm_path: Path | None = None, imdb_id: str | None = None) -> str | None:
    """Return the URL to write into a .strm file.
    In Catbox mode this is a proxy URL pointing at /stream/<token>.
    Otherwise it is the direct TorBox CDN URL.
    """
    torrent_id = item.get("id")
    if settings.get("CATBOX_MODE", False):
        import catbox
        magnet = item.get("magnet") or f"magnet:?xt=urn:btih:{item.get('hash')}"
        title = f"{info.get('title','')} ({info['year']})" if info.get("year") else info.get("title", file_name)
        # Store the .strm path and episode like the lazy writers do. Without a
        # strm_path the row is invisible to everything keyed on it (folder
        # merges and renames, the missing-file rebuild, the same-hash guard
        # in process_torrent), and its file lives on as an orphan.
        token = catbox.register(
            info_hash=(item.get("hash") or "").lower(),
            magnet=magnet,
            title=title,
            media_type=media_type,
            torbox_id=torrent_id,
            file_id=file_id,
            strm_path=str(strm_path) if strm_path else None,
            imdb_id=imdb_id,
            season=info.get("season"),
            episode=info.get("episode"),
            year=info.get("year"),
        )
        return catbox.proxy_url(token)
    return _get_stream_url(torrent_id, file_id)


def _drop_unwritten_token(url: str | None) -> None:
    """Delete the virtual item behind a proxy URL whose .strm was not written,
    so a skipped write does not leave a row without a file."""
    if not url or "/stream/" not in url or not settings.get("CATBOX_MODE", False):
        return
    token = url.rsplit("/stream/", 1)[1].strip("/")
    if token:
        db.delete_virtual_item(token)


def process_torrent(item: dict, canonical_title: str | None = None,
                     imdb_id: str | None = None, tmdb_id: int | None = None) -> int:
    """Create .strm files for all video files in a ready torrent. Returns new file count.

    canonical_title/imdb_id/tmdb_id: when the caller already knows which show/movie
    this torrent belongs to (e.g. right after adding it for a specific request),
    pass them so the folder uses the known canonical title instead of whatever
    _parse_info() derives from this particular torrent's raw name. Different
    torrent uploaders name the same show differently, so leaving every add to
    parse its own folder name is how the same series ends up in 5+ separate
    folders. A tvshow.nfo is also written so later duplicate-merge passes can
    match reliably by IMDb id instead of by fuzzy title guessing.
    """
    torrent_id = item.get('id')
    torrent_name = _clean_torrent_name(item.get('name') or '')
    files = item.get('files') or []

    if not torbox_mod._is_ready(item):
        return 0

    # In Catbox mode: if this hash is already registered and the strm still exists on disk,
    # skip entirely  -  avoids creating a second folder with the torrent-parsed title
    # when the movie was originally added with the TMDB title.
    if settings.get("CATBOX_MODE", False):
        info_hash = (item.get('hash') or '').lower()
        if info_hash:
            existing = db.get_virtual_item_by_hash(info_hash)
            if existing and existing.get('strm_path') and Path(existing['strm_path']).exists():
                log.debug("process_torrent: %s already has strm at %s  -  skipping",
                          torrent_name, existing['strm_path'])
                return 0

    is_series = (_parse_info(torrent_name, torrent_name) or {}).get('type') in ('episode', 'series')
    if not is_series and _TRAILER_RE.search(_clean(torrent_name)):
        log.debug("Skipping trailer torrent %s (%s)", torrent_id, torrent_name)
        return 0
    if is_series:
        video_files = [f for f in files if _is_video(f.get('name') or '') and not _is_trailer(f)]
    else:
        main_file = _pick_main_movie_file(files)
        video_files = [main_file] if main_file else []

    if not video_files:
        log.debug("No suitable video files in torrent %s (%s)", torrent_id, torrent_name)
        return 0

    written = 0
    nfo_written = False
    for f in video_files:
        file_id = f.get('id')
        file_name = f.get('name') or ''
        info = _parse_info(torrent_name, file_name)
        if info is None or info['type'] == 'series':
            log.warning("Cannot determine placement: torrent=%r file=%r", torrent_name, file_name)
            continue
        if canonical_title and info['type'] != 'movie':
            clean_canonical = _safe(canonical_title)
            if clean_canonical:
                info = dict(info, title=clean_canonical)
        if imdb_id and info['type'] == 'episode':
            import episode_scheme
            info = dict(info, episode=episode_scheme.tmdb_episode_number(
                imdb_id, info['season'], info['episode']))
        path = _strm_path(info)
        if path.exists():
            continue
        url = _resolve_url(item, file_id, file_name, info,
                           info['type'] if info['type'] == 'movie' else 'series',
                           strm_path=path, imdb_id=imdb_id)
        if not url:
            continue
        if not _write_strm(path, url, imdb_id=imdb_id):
            _drop_unwritten_token(url)
        else:
            written += 1
            if imdb_id and info['type'] != 'movie' and not nfo_written:
                series_root = path.parent.parent
                tvshow_nfo = series_root / "tvshow.nfo"
                if not tvshow_nfo.exists():
                    _write_nfo(path, imdb_id, tmdb_id=tmdb_id, nfo_path=tvshow_nfo,
                               media_type="series", show_title=canonical_title)
                nfo_written = True

    return written


def create_strm_for_torrent(torrent_id: int, title: str, media_type: str,
                             imdb_id: str | None = None, tmdb_id: int | None = None) -> int:
    """
    Immediately create .strm file(s) for a just-added torrent.
    For movies: uses file_id=0 (fast, ~1 API call).
    For series: fetches the torrent's file list from mylist and creates per-episode .strm files.
    Returns count of new files written.
    """
    item = torbox_mod.find_by_id(torrent_id)
    if not item:
        log.warning("Torrent %s not found in mylist for strm creation", torrent_id)
        return 0
    if not torbox_mod._is_ready(item):
        log.info("Torrent %s (%s) not ready yet  -  skipping strm creation for now", torrent_id, title)
        return 0

    if media_type == 'movie':
        main_file = _pick_main_movie_file(item.get('files') or [])
        if not main_file:
            log.warning("No suitable video file in torrent %s", torrent_id)
            return 0
        yr = _YEAR_RE.search(title)
        year = int(yr.group(1)) if yr else None
        clean_title = _safe(title[:yr.start()].strip() if yr else title)
        folder = f"{clean_title} ({year})" if year else clean_title
        path = Path(MEDIA_PATH) / 'movies' / folder / f"{folder}.strm"
        if path.exists():
            # Typically the lazy .strm written when the request was registered.
            # Registering here too only left a second token that no file used.
            return 0
        info = {'type': 'movie', 'title': clean_title, 'year': year}
        url = _resolve_url(item, main_file['id'], main_file.get('name', ''), info, 'movie',
                           strm_path=path, imdb_id=imdb_id)
        if not url:
            return 0
        written = _write_strm(path, url, imdb_id=imdb_id)
        if not written:
            _drop_unwritten_token(url)
        if written and (imdb_id or tmdb_id):
            _write_nfo(path, imdb_id, tmdb_id)
        return 1 if written else 0

    return process_torrent(item, canonical_title=title, imdb_id=imdb_id, tmdb_id=tmdb_id)


def scan_torbox_library() -> dict:
    """Reconcile TorBox's own library against ours: find torrents TorBox already
    has cached that we have no record of (e.g. after a DB reset, or content
    added outside Mycelium) and materialize .strm files for them.

    For each unknown torrent, guesses title/year/season/episode from the
    release name, resolves a real title via TMDB when possible so the item
    lands in a properly named, deduplicated folder (same canonical-title path
    normal requests use), and falls back to the raw parsed name otherwise.
    """
    import tmdb
    items = torbox_mod.list_torrents(force_refresh=True)
    scanned = imported = skipped = failed = 0
    for item in items:
        if not torbox_mod._is_ready(item):
            continue
        scanned += 1
        info_hash = (item.get('hash') or '').lower()
        if not info_hash:
            skipped += 1
            continue
        if db.get_virtual_item_by_hash(info_hash):
            skipped += 1
            continue
        try:
            torrent_name = _clean_torrent_name(item.get('name') or '')
            guess = _parse_info(torrent_name, torrent_name)
            if not guess:
                skipped += 1
                continue
            media_type = 'series' if guess['type'] in ('episode', 'series') else 'movie'
            imdb_id = None
            try:
                if media_type == 'movie':
                    imdb_id = tmdb.search_movie(guess['title'], guess.get('year'))
                else:
                    imdb_id = tmdb.search_tv(guess['title'])
            except Exception as exc:
                log.debug("scan_torbox_library: TMDB lookup failed for %r: %s", guess['title'], exc)
            resolved_title = tmdb.display_title(imdb_id, media_type) if imdb_id else None
            if resolved_title:
                title = resolved_title
            elif guess['type'] == 'movie' and guess.get('year'):
                title = f"{guess['title']} ({guess['year']})"
            else:
                title = guess['title']
            written = create_strm_for_torrent(item['id'], title, media_type, imdb_id=imdb_id)
            if written:
                imported += 1
            else:
                skipped += 1
        except Exception as exc:
            log.warning("scan_torbox_library: failed for %s: %s", item.get('name'), exc)
            failed += 1
    log.info("scan_torbox_library: scanned=%d imported=%d skipped=%d failed=%d",
              scanned, imported, skipped, failed)
    return {"scanned": scanned, "imported": imported, "skipped": skipped, "failed": failed}


def create_series_strms_from_files(torrent_name: str, files_with_urls: list) -> int:
    """For a season-pack torrent on any debrid provider, write per-episode .strm
    files. files_with_urls is a list of (file_dict_with_path_and_size, direct_url).
    Returns count of new files written."""
    written = 0
    for f, url in files_with_urls:
        file_name = (f.get("path") or f.get("name") or "").lstrip("/").split("/")[-1]
        info = _parse_info(torrent_name, file_name)
        if not info or info["type"] != "episode":
            log.debug("Skip non-episode file: %s", file_name)
            continue
        path = _strm_path(info)
        if path.exists():
            continue
        try:
            atomic_write_text(path, url)
            log.info("Created series .strm: %s", path)
            written += 1
        except Exception as exc:
            log.warning("Could not write series .strm %s: %s", path, exc)
    return written


def create_episode_strm_from_url(title: str, season: int, episode: int,
                                   url: str) -> Path | None:
    """Write a single-episode .strm at series/{Title}/Season XX/{Title} SnnEmm.strm."""
    if not url:
        return None
    clean_title = _safe(title)
    if not clean_title:
        return None
    season_folder = f"Season {season:02d}"
    file_name = f"{clean_title} S{season:02d}E{episode:02d}.strm"
    path = Path(MEDIA_PATH) / "series" / clean_title / season_folder / file_name
    if path.exists():
        return path
    try:
        atomic_write_text(path, url)
        log.info("Created episode .strm: %s", path)
        return path
    except Exception as exc:
        log.warning("Could not write episode .strm %s: %s", path, exc)
        return None


def create_movie_strm_from_url(title: str, url: str) -> Path | None:
    """Write a movie .strm pointing at a direct CDN URL (e.g. RealDebrid).
    Parses year from the title and builds the standard movies/Title (Year)/Title (Year).strm
    path. Returns the written path, or None on failure."""
    if not url:
        return None
    yr = _YEAR_RE.search(title)
    year = int(yr.group(1)) if yr else None
    clean_title = _safe(title[:yr.start()].strip() if yr else title)
    folder = f"{clean_title} ({year})" if year else clean_title
    path = Path(MEDIA_PATH) / "movies" / folder / f"{folder}.strm"
    if path.exists():
        return path
    try:
        atomic_write_text(path, url)
        log.info("Created RD .strm: %s", path)
        return path
    except Exception as exc:
        log.warning("Could not write RD .strm %s: %s", path, exc)
        return None


def _run_once_catbox(maintenance_held: bool = False) -> int:
    """Catbox mode: rebuild any .strm files that are missing from disk.

    virtual_items is the source of truth  -  torrents are not in TorBox when
    idle-released, so scanning mylist would find nothing.

    The row list is a snapshot, and checking ~100k paths takes minutes. Cleanup
    renames and merges show folders under _maintenance_lock during that time
    and rebinds the rows, so a snapshot path can look missing only because its
    folder moved. Rewriting it recreated the old folder as a second copy of the
    show. Each rebuild therefore holds the maintenance lock (unless the caller
    already does) and re-reads the row, and writes only while the row is still
    bound to the same missing path. While maintenance runs, the pass stops and
    the next run picks up anything still missing.
    """
    import catbox
    items = db.get_all_virtual_items()
    recreated = 0
    deferred = False
    for item in items:
        strm_path = item.get("strm_path")
        if not strm_path:
            continue
        path = Path(strm_path)
        if path.exists():
            continue
        if not maintenance_held and not _maintenance_lock.acquire(blocking=False):
            deferred = True
            break
        try:
            current = db.get_virtual_item(item["token"])
            if not current or current.get("strm_path") != strm_path:
                log.info(
                    "Not recreating %s: token %s is now bound to %s",
                    path, item["token"], (current or {}).get("strm_path"),
                )
                continue
            if path.exists():
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if _write_strm(path, catbox.proxy_url(item["token"]), imdb_id=current.get("imdb_id")):
                log.info("Recreated missing catbox .strm: %s", path.name)
                recreated += 1
        finally:
            if not maintenance_held:
                _maintenance_lock.release()
    if deferred:
        log.info("strm_generator catbox: maintenance is running, deferring the missing .strm rebuild to the next run")
    log.info("strm_generator catbox: %d missing .strm file(s) recreated from virtual_items", recreated)
    return recreated


def run_once(maintenance_held: bool = False) -> int:
    """Create any missing .strm files. In catbox mode uses virtual_items DB as
    source of truth; otherwise scans TorBox mylist. Pass maintenance_held=True
    only from code that already holds _maintenance_lock."""
    if settings.get("CATBOX_MODE", False):
        return _run_once_catbox(maintenance_held=maintenance_held)
    log.info("strm_generator: scanning TorBox mylist")
    try:
        torrents = torbox_mod.list_torrents()
    except Exception as exc:
        log.error("strm_generator: mylist failed: %s", safe_exc(exc))
        return 0
    total = sum(process_torrent(t) for t in torrents)
    log.info("strm_generator: %d new .strm file(s) created", total)
    return total


def run_and_refresh(maintenance_held: bool = False) -> None:
    """Run strm generation and trigger Jellyfin scan if any new files were created."""
    new_files = run_once(maintenance_held=maintenance_held)
    import nfo_generator
    nfo_generator.generate_all(lookup_missing=False)
    if new_files > 0:
        jellyfin.refresh_library()
    # Self-healing: proactive health probe of a small sample of existing strms.
    try:
        _self_heal_sample()
    except Exception as exc:
        log.debug("Self-heal sample failed: %s", safe_exc(exc))


def migrate_to_canonical_names() -> dict:
    """One-time migration: rename all movie folders to TMDB canonical names
    and merge duplicate folders that share the same imdb_id.

    Acquires _maintenance_lock so repair cannot run simultaneously.

    Rules:
    - imdb_id is the key (read from .nfo files)
    - Canonical name = TMDB title + year; falls back to current name if TMDB fails
    - Multiple folders for same imdb_id → keep the one with .strm (or most files),
      delete the rest
    - Updates virtual_items.strm_path in DB for any renamed/merged folders

    Returns: {scanned, renamed, merged, skipped, errors, no_imdb}
    """
    if not _maintenance_lock.acquire(blocking=False):
        log.warning("migrate_to_canonical_names: maintenance already running  -  skipping")
        return {"scanned": 0, "renamed": 0, "merged": 0, "skipped": 0, "errors": 0,
                "no_imdb": 0, "deferred": "maintenance_busy"}
    try:
        return _migrate_to_canonical_names_locked()
    finally:
        _maintenance_lock.release()


def _migrate_to_canonical_names_locked() -> dict:
    import re as _re
    import shutil

    root = Path(MEDIA_PATH) / "movies"
    if not root.exists():
        return {"scanned": 0, "renamed": 0, "merged": 0, "skipped": 0, "errors": 0,
                "no_imdb": 0, "deferred": "media_unavailable"}

    def _read_imdb(folder: Path) -> str | None:
        for nfo in folder.glob("*.nfo"):
            try:
                text = nfo.read_text(encoding="utf-8", errors="ignore")
                m = _re.search(
                    r"<imdbid>(tt\d+)</imdbid>"
                    r"|<uniqueid[^>]*type=['\"]imdb['\"][^>]*>(tt\d+)</uniqueid>"
                    r"|(tt\d{7,})",
                    text,
                )
                if m:
                    return next(g for g in m.groups() if g)
            except Exception:
                pass
        return None

    def _do_rename(old: Path, new: Path) -> bool:
        try:
            old.rename(new)
            # Update DB strm_path: any virtual_item pointing into old folder.
            # rename_virtual_item_paths() anchors the match to a directory
            # boundary (trailing "/"), unlike update_virtual_strm_path_prefix()
            # - without that, renaming "Alien (1979)" would also corrupt
            # strm_path rows for a sibling folder like "Alien (1979) Directors
            # Cut" whose name happens to start with the same string.
            db.rename_virtual_item_paths(str(old), str(new))
            # Rename .strm/.nfo files inside that still use the old folder stem
            old_stem = old.name
            new_stem = new.name
            for suffix in (".strm", ".nfo"):
                old_file = new / (old_stem + suffix)
                if old_file.exists():
                    new_file = new / (new_stem + suffix)
                    if not new_file.exists():
                        old_file.rename(new_file)
                        if suffix == ".strm":
                            db.update_virtual_item_strm_path(str(old_file), str(new_file))
            log.info("migrate: renamed '%s' → '%s'", old.name, new.name)
            return True
        except Exception as exc:
            log.error("migrate: rename failed %s → %s: %s", old.name, new.name, exc)
            return False

    def _do_delete(folder: Path, keep: Path) -> None:
        """Merge any .strm this duplicate has that `keep` doesn't, then remove
        it - unlike a plain rmtree, this can't silently lose a differently
        named/quality .strm (or its virtual_item row) that only existed in
        the folder being discarded."""
        fully_merged = True
        for strm in folder.glob("*.strm"):
            dest = keep / strm.name
            if dest.exists():
                db.delete_virtual_item_by_strm_path(str(strm))
                continue
            try:
                content = strm.read_text(encoding="utf-8")
                dest.write_text(content, encoding="utf-8")
            except Exception as exc:
                log.warning("migrate: could not copy %s to %s: %s", strm, dest, exc)
                fully_merged = False
                continue
            db.update_virtual_item_strm_path(str(strm), str(dest))
        if not fully_merged:
            log.warning("migrate: not all files could be merged out of '%s' - leaving folder in place",
                        folder.name)
            return
        try:
            shutil.rmtree(folder)
            log.info("migrate: deleted duplicate '%s'", folder.name)
        except Exception as exc:
            log.error("migrate: delete failed %s: %s", folder.name, exc)

    # Build map: imdb_id → list of folders
    by_imdb: dict[str, list[Path]] = {}
    no_imdb_count = 0
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        imdb_id = _read_imdb(folder)
        if imdb_id:
            by_imdb.setdefault(imdb_id.lower(), []).append(folder)
        else:
            no_imdb_count += 1

    scanned = sum(len(v) for v in by_imdb.values()) + no_imdb_count
    renamed = merged = skipped = errors = 0

    for imdb_id, folders in by_imdb.items():
        try:
            canonical = _canonical_movie_folder(imdb_id)
            if not canonical:
                log.debug("migrate: no canonical name for %s  -  skipping", imdb_id)
                skipped += len(folders)
                continue

            canonical_path = root / canonical

            if len(folders) == 1:
                folder = folders[0]
                if folder.resolve() == canonical_path.resolve():
                    skipped += 1
                    continue
                if canonical_path.exists():
                    log.warning("migrate: target '%s' already exists for %s  -  skipping",
                                canonical, imdb_id)
                    skipped += 1
                    continue
                if _do_rename(folder, canonical_path):
                    renamed += 1
                else:
                    errors += 1
            else:
                # Multiple folders → pick best (has .strm > most files), delete rest
                def _score(f: Path) -> int:
                    return int(any(f.glob("*.strm"))) * 1000 + len(list(f.iterdir()))

                ordered = sorted(folders, key=_score, reverse=True)
                keep = ordered[0]

                # Rename best folder to canonical if needed
                if keep.resolve() != canonical_path.resolve():
                    if canonical_path.exists():
                        # canonical already exists  -  it might be one of the others
                        if canonical_path in ordered:
                            keep = canonical_path
                        else:
                            log.warning("migrate: canonical '%s' exists but isn't in group  -  skipping",
                                        canonical)
                            skipped += len(folders)
                            continue
                    else:
                        if not _do_rename(keep, canonical_path):
                            errors += 1
                            continue
                        keep = canonical_path
                        renamed += 1

                # Delete duplicates
                for dup in ordered[1:]:
                    if dup.resolve() == keep.resolve():
                        continue
                    _do_delete(dup, keep)
                    merged += 1

        except Exception as exc:
            log.error("migrate: error processing %s: %s", imdb_id, exc)
            errors += 1

    log.info("migrate_to_canonical_names: scanned=%d renamed=%d merged=%d skipped=%d errors=%d no_imdb=%d",
             scanned, renamed, merged, skipped, errors, no_imdb_count)
    return {
        "scanned": scanned,
        "renamed": renamed,
        "merged": merged,
        "skipped": skipped,
        "errors": errors,
        "no_imdb": no_imdb_count,
    }


def repair_expired_strms(media_type: str = "movie") -> dict:
    """Find and fix all unplayable movie entries.

    Three kinds of breakage handled:
    1. Movie folder exists but has NO .strm file at all (NFO/poster present,
       added via generate-nfos before processor ran or after .strm was lost).
    2. Direct TorBox CDN URL in .strm  -  expired after ~24h.
    3. Catbox proxy URL whose token is NOT in virtual_items DB  -  404 on play.

    Repair strategy for each broken item:
      a. If a virtual_item exists for that imdb_id → write/rewrite the .strm
         to point at the correct catbox proxy URL.
      b. Otherwise → delete the broken .strm (if any) and requeue via processor
         so it gets a fresh catbox token on the next pass.
    Returns a summary dict with counts.
    """
    if not _maintenance_lock.acquire(blocking=False):
        log.warning("repair_expired_strms: maintenance already running  -  skipping")
        return {"scanned": 0, "ok": 0, "missing_strm": 0, "orphaned_tokens": 0,
                "relinked": 0, "requeued": 0, "skipped": 0, "deferred": "maintenance_busy"}
    try:
        return _repair_expired_strms_locked(media_type)
    finally:
        _maintenance_lock.release()


def _repair_expired_strms_locked(media_type: str = "movie") -> dict:
    import re as _re
    import catbox as _catbox
    catbox_base = _catbox.catbox_host().rstrip("/") + "/stream/"

    media = Path(MEDIA_PATH)
    sub = "movies" if media_type == "movie" else "series"
    root = media / sub
    if not root.is_dir():
        return {"scanned": 0, "ok": 0, "missing_strm": 0, "orphaned_tokens": 0,
                "relinked": 0, "requeued": 0, "skipped": 0, "deferred": "media_unavailable"}

    scanned = ok = missing = orphaned = relinked = requeued = skipped = errors = 0

    def _nfo_imdb(folder: Path) -> str | None:
        for nfo in folder.glob("*.nfo"):
            try:
                text = nfo.read_text(encoding="utf-8", errors="ignore")
                m = _re.search(
                    r"<imdbid>(tt\d+)</imdbid>"
                    r"|<uniqueid[^>]*type=['\"]imdb['\"][^>]*>(tt\d+)</uniqueid>"
                    r"|(tt\d{7,})",
                    text,
                )
                if m:
                    return next(g for g in m.groups() if g)
            except Exception:
                pass
        return None

    def _requeue(imdb_id: str, title: str, strm_path: Path | None) -> bool:
        """Delete broken .strm (if any) and kick off processor."""
        nonlocal errors
        if strm_path and strm_path.exists():
            try:
                strm_path.unlink()
            except Exception:
                errors += 1
        try:
            import processor as _proc
            from webhook_parser import MediaRequest as _MR
            import threading as _t
            req = _MR(title=title, media_type=media_type, imdb_id=imdb_id, seasons=[])
            _t.Thread(target=_proc.process, args=(req,),
                      name=f"repair-{imdb_id}", daemon=True).start()
            return True
        except Exception as exc:
            log.warning("repair_strms: requeue failed for %s: %s", imdb_id, exc)
            errors += 1
            return False

    def _relink(imdb_id: str, strm_path: Path) -> bool:
        """Write/rewrite strm_path to the catbox proxy URL for imdb_id. Returns True on success."""
        items = db.get_virtual_items_by_imdb(imdb_id, media_type)
        if not items:
            return False
        item = next((i for i in items if i.get("strm_path") == str(strm_path)), items[0])
        new_url = _catbox.proxy_url(item["token"])
        try:
            atomic_write_text(strm_path, new_url)
            log.info("repair_strms: wrote %s → token %s", strm_path.name, item["token"])
            return True
        except Exception as exc:
            log.warning("repair_strms: could not write %s: %s", strm_path, exc)
            return False

    # ── Pass 1: folders with NO .strm file ────────────────────────────────────
    for movie_dir in root.iterdir():
        if not movie_dir.is_dir():
            continue
        strms = list(movie_dir.glob("*.strm"))
        if strms:
            continue  # has at least one .strm  -  handled in pass 2
        # Skip if a sibling folder with the same normalised title already has a .strm.
        norm = _norm_title(movie_dir.name)
        if any(
            sib.is_dir() and sib != movie_dir
            and _norm_title(sib.name) == norm
            and any(sib.glob("*.strm"))
            for sib in root.iterdir()
        ):
            log.debug("repair_strms: skipping %s  -  duplicate of sibling with .strm", movie_dir.name)
            skipped += 1
            continue
        # No .strm  -  check if there's a .nfo we can use to requeue
        imdb_id = _nfo_imdb(movie_dir)
        if not imdb_id:
            log.debug("repair_strms: no .nfo imdb_id in %s  -  skipping", movie_dir.name)
            skipped += 1
            continue
        # A folder without a .strm can be a leftover duplicate of the folder its
        # item is bound to, for example "Title (2025)" beside the renamed
        # "Title (2025) {imdb-tt...}". The name check above misses that case.
        # Writing here would recreate the duplicate as a same-token orphan, so
        # skip while the item's bound .strm lives in another folder.
        bound = [
            i.get("strm_path") for i in db.get_virtual_items_by_imdb(imdb_id, media_type)
            if i.get("strm_path")
        ]
        elsewhere = [p for p in bound if Path(p).parent != movie_dir and Path(p).is_file()]
        if elsewhere and not any(Path(p).parent == movie_dir for p in bound):
            log.info("repair_strms: not recreating %s: its token is bound to %s",
                     movie_dir.name, elsewhere[0])
            skipped += 1
            continue
        missing += 1
        expected_strm = movie_dir / f"{movie_dir.name}.strm"
        if _relink(imdb_id, expected_strm):
            relinked += 1
        else:
            log.info("repair_strms: no virtual_item for %s  -  requeuing", movie_dir.name)
            if _requeue(imdb_id, movie_dir.name, None):
                requeued += 1

    # ── Pass 2: existing .strm files that are broken ──────────────────────────
    for strm_path in root.rglob("*.strm"):
        scanned += 1
        try:
            url = strm_path.read_text(encoding="utf-8").strip()
        except Exception:
            skipped += 1
            errors += 1
            continue

        # Valid catbox proxy URL  -  verify token is in DB.
        if url.startswith(catbox_base):
            m = _re.search(r"/stream/([a-f0-9]{16})$", url)
            token = m.group(1) if m else None
            if token and db.get_virtual_item(token):
                ok += 1
                continue
            orphaned += 1
            log.warning("repair_strms: orphaned token %s in %s", token, strm_path.name)
            # Fall through to repair below.

        movie_folder = strm_path.parent
        imdb_id = _nfo_imdb(movie_folder)
        if not imdb_id:
            log.warning("repair_strms: no imdb_id for %s  -  skipping", strm_path)
            skipped += 1
            continue

        if _relink(imdb_id, strm_path):
            relinked += 1
        else:
            if _requeue(imdb_id, movie_folder.name, strm_path):
                requeued += 1

    log.info(
        "repair_strms: missing=%d ok=%d orphaned=%d relinked=%d requeued=%d skipped=%d",
        missing, ok, orphaned, relinked, requeued, skipped,
    )
    return {
        "scanned": scanned, "ok": ok, "missing_strm": missing,
        "orphaned_tokens": orphaned, "relinked": relinked,
        "requeued": requeued, "skipped": skipped, "errors": errors,
    }


def cleanup_duplicate_strms() -> dict:
    """Remove extra .strm (and matching .nfo) files from folders that have more than one.
    Keeps the .strm whose stem matches the folder name; falls back to the one whose
    token has an imdb_id set in virtual_items."""
    if not _maintenance_lock.acquire(blocking=False):
        log.warning("cleanup_duplicate_strms: maintenance already running  -  skipping")
        return {"scanned": 0, "cleaned": 0, "skipped": 0, "errors": 0,
                "deferred": "maintenance_busy"}
    try:
        return _cleanup_duplicate_strms_locked()
    finally:
        _maintenance_lock.release()


def _cleanup_duplicate_strms_locked() -> dict:
    root = Path(MEDIA_PATH) / "movies"
    if not root.exists():
        return {"scanned": 0, "cleaned": 0, "skipped": 0, "errors": 0,
                "deferred": "media_unavailable"}

    scanned = cleaned = skipped = errors = 0

    for movie_dir in root.iterdir():
        if not movie_dir.is_dir():
            continue
        strms = list(movie_dir.glob("*.strm"))
        if len(strms) <= 1:
            continue

        scanned += 1
        canonical_stem = movie_dir.name

        # Prefer the .strm whose stem matches the folder name
        keep = next((s for s in strms if s.stem == canonical_stem), None)

        # Fallback: prefer one whose token has imdb_id in DB
        if keep is None:
            for s in strms:
                try:
                    token = s.read_text(encoding="utf-8").strip().rstrip("/").split("/")[-1]
                    item = db.get_virtual_item(token)
                    if item and item.get("imdb_id"):
                        keep = s
                        break
                except Exception:
                    pass

        # Last resort: keep alphabetically first
        if keep is None:
            keep = sorted(strms)[0]

        # If keep doesn't have the canonical name, rename it and update DB
        if keep.stem != canonical_stem:
            new_path = keep.parent / (canonical_stem + ".strm")
            if not new_path.exists():
                try:
                    keep.rename(new_path)
                    db.update_virtual_item_strm_path(str(keep), str(new_path))
                    nfo_old = keep.with_suffix(".nfo")
                    nfo_new = new_path.with_suffix(".nfo")
                    if nfo_old.exists() and not nfo_new.exists():
                        nfo_old.rename(nfo_new)
                    keep = new_path
                except Exception as exc:
                    log.warning("cleanup_duplicate_strms: could not rename %s: %s", keep, exc)
                    skipped += 1
                    errors += 1
                    continue

        # Remove all other .strm files and their .nfo sidecars
        for s in list(movie_dir.glob("*.strm")):
            if s.resolve() == keep.resolve():
                continue
            nfo = s.with_suffix(".nfo")
            if nfo.exists():
                try:
                    nfo.unlink()
                except Exception as exc:
                    log.warning("cleanup_duplicate_strms: could not remove %s: %s", nfo, exc)
                    errors += 1
            try:
                s.unlink()
                log.info("cleanup_duplicate_strms: removed extra strm %s in %s", s.name, movie_dir.name)
                cleaned += 1
            except Exception as exc:
                log.warning("cleanup_duplicate_strms: could not remove %s: %s", s, exc)
                errors += 1

    log.info("cleanup_duplicate_strms: scanned=%d cleaned=%d skipped=%d", scanned, cleaned, skipped)
    return {"scanned": scanned, "cleaned": cleaned, "skipped": skipped, "errors": errors}


def _self_heal_sample(sample_size: int = 10) -> None:
    """HEAD-check a random sample of existing .strm files. If a high fraction
    fail, log a warning and let the next cleanup cycle do the heavy lifting."""
    import random
    media = Path(MEDIA_PATH)
    if not media.is_dir():
        return
    strms: list[Path] = []
    for sub in ("movies", "series"):
        d = media / sub
        if d.is_dir():
            strms.extend(d.rglob("*.strm"))
    if len(strms) <= 5:
        return
    sample = random.sample(strms, min(sample_size, len(strms)))
    bad = 0
    for s in sample:
        try:
            url = s.read_text(encoding="utf-8").strip()
        except Exception:
            continue
        # Catbox proxy URLs are materialized lazily. Probing them would add ten
        # random torrents, consume TorBox slots, and look like Plex playback.
        if "/stream/" in url and url.startswith(("http://", "https://")):
            continue
        try:
            r = req_lib.head(url, timeout=5, allow_redirects=True)
            if r.status_code >= 400:
                bad += 1
        except Exception:
            bad += 1
    if bad and bad / len(sample) >= 0.3:
        log.warning("Self-heal probe: %d/%d sampled strms failed; cleanup will repair",
                    bad, len(sample))
