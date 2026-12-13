"""Signed integration API facade: the HTTP boundary only.

Implemented: GET me, capabilities, requests (list and one), and catalog metadata
reads through integration_catalog_service, isolated non-automatic saved people, and
owned watchlist pages/mutations backed by an explicitly selected current source.
Other allowlisted operations authenticate and answer 503 capability_unqualified.

Authentication is the receiver in integration_auth.py. This blueprint never reads the
browser session or cookies, never trusts forwarded-URI headers, and never builds the
signed target from path plus query string: the raw request target must come from the
server-owned WSGI variable RAW_URI (set by gunicorn from the request line). If it is
absent, or is not origin-form, the request fails closed with 503.

Header note: WSGI folds duplicate headers into one comma-joined value before this code
runs, so duplicate-header framing is not provable here. Comma-folded security headers
fail closed in the receiver, and edge/gunicorn duplicate-header behaviour still needs
its own qualification.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from flask import Blueprint, Response, jsonify, request
from werkzeug.routing import BaseConverter
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

import integration_auth as ia
import integration_catalog_service as catalog
import integration_personalization as personalization
import integration_watchlist_overlay as watchlist_overlay
import integration_watchlist_service as watchlist

log = logging.getLogger(__name__)

API_VERSION = "1"
ENDPOINT = "integration_v1.dispatch"
PREFIX = "/integration/v1"
ALLOWED_METHODS = ("GET", "POST", "DELETE")
LIST_MAX = 100
UNKNOWN_AVAILABILITY = {"state": "unknown", "entitlement": "unknown",
                        "lookup": "unknown", "playability": "unknown"}
LIMITS = {"request_body_bytes": ia.MAX_BODY_BYTES,
          "authorization_bytes": ia.MAX_AUTHORIZATION_BYTES,
          "request_episodes": 500, "request_seasons": 100, "list_page_size": LIST_MAX}
OPERATION_NAMES = (
    "me.read", "catalog.search", "catalog.rails", "catalog.details", "catalog.seasons",
    "genres.read", "providers.read", "genre-tabs.read", "people.read", "follows.read",
    "follows.write", "availability.read", "watchlist.read", "watchlist.write",
    "requests.read", "requests.write", "playback-contexts.write", "issues.read", "issues.write",
)
ADVERTISED = ("me.read", "requests.read")

_ID = r"[1-9][0-9]{0,9}"
_RID = r"[1-9][0-9]{0,15}"
_RAILS = "trending|popular|top-rated|now-playing|upcoming|on-the-air|by-provider|by-genre"
_RAIL_KEYS = frozenset({"type", "region", "window", "provider_id", "genre_id",
                        "year_from", "year_to", "page"})
_LIST_KEYS = frozenset({"before_id", "limit"})
_NONE: frozenset = frozenset()


@dataclass(frozen=True)
class Route:
    name: str
    methods: frozenset
    pattern: re.Pattern
    scope: str
    keys: frozenset
    role: str = ia.VIEWER
    handler: str = "unqualified"


def _r(name, methods, pattern, scope, keys=_NONE, role=ia.VIEWER, handler="unqualified"):
    return Route(name, frozenset(methods.split("/")),
                 re.compile("^" + PREFIX + pattern + "$"), scope, keys, role, handler)


ROUTES: tuple[Route, ...] = (
    _r("me", "GET", "/me", "catalog:read", handler="me"),
    _r("capabilities", "GET", "/capabilities", "catalog:read", handler="capabilities"),
    _r("catalog.search", "GET", "/catalog/search", "catalog:read", frozenset({"q", "page", "type"}), handler="catalog.search"),
    _r("catalog.rails", "GET", "/catalog/rails/(" + _RAILS + ")", "catalog:read", _RAIL_KEYS, handler="catalog.rails"),
    _r("catalog.details", "GET", "/catalog/(movie|tv)/(" + _ID + ")", "catalog:read", handler="catalog.details"),
    _r("catalog.seasons", "GET", "/catalog/tv/(" + _ID + ")/seasons/(0|[1-9][0-9]{0,3})", "catalog:read", handler="catalog.seasons"),
    _r("genres", "GET", "/genres", "catalog:read", frozenset({"type"}), handler="genres.read"),
    _r("providers", "GET", "/providers", "catalog:read", frozenset({"type", "region"}), handler="providers.read"),
    _r("genre-tabs", "GET", "/genre-tabs", "catalog:read", handler="genre-tabs.read"),
    _r("people", "GET", "/people/(" + _ID + ")", "catalog:read", handler="people.read"),
    _r("follows.read", "GET", "/follows", "watchlist:read", handler="follows_read"),
    _r("follows.write", "POST/DELETE", "/follows/(" + _ID + ")", "watchlist:write", handler="follows_write"),
    _r("watchlist.read", "GET", "/watchlist", "watchlist:read", _LIST_KEYS, handler="watchlist_read"),
    _r("watchlist.write", "POST/DELETE", "/watchlist", "watchlist:write", handler="watchlist_write"),
    _r("requests.list", "GET", "/requests", "requests:read", _LIST_KEYS, handler="requests_list"),
    _r("requests.get", "GET", "/requests/(" + _RID + ")", "requests:read", handler="requests_get"),
    _r("requests.write", "POST", "/requests", "requests:write", handler="requests_write"),
    _r("availability", "POST", "/availability", "availability:read"),
    _r("playback-contexts", "POST", "/playback-contexts", "playback-contexts:write"),
    _r("issues.list", "GET", "/issues", "issues:read", _LIST_KEYS),
    _r("issues.get", "GET", "/issues/(" + _RID + ")", "issues:read"),
    _r("issues.write", "POST", "/issues", "issues:write"),
    _r("readers", "POST", "/readers", "readers:write", role=ia.SERVICE),
)


# ── envelope ────────────────────────────────────────────────────────────────

def _meta() -> dict:
    return {"correlation_id": str(uuid.uuid4()),
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def _finish(response: Response, status: int, extra: dict | None = None) -> Response:
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    for name, value in (extra or {}).items():
        response.headers[name] = value
    return response


def ok(data: dict, status: int = 200) -> Response:
    return _finish(jsonify({"api_version": API_VERSION, "data": data, "meta": _meta()}), status)


def fail(code: str, status: int, message: str, retryable: bool = False,
         extra: dict | None = None) -> Response:
    body = {"api_version": API_VERSION,
            "error": {"code": code, "message": message, "retryable": bool(retryable)},
            "meta": _meta()}
    headers = dict(extra or {})
    if status == 401:
        headers.setdefault("WWW-Authenticate", "Bearer")
    return _finish(jsonify(body), status, headers)


def not_found() -> Response:
    return fail("not_found", 404, "not found")


# ── per-viewer bounded token bucket ─────────────────────────────────────────

class Buckets:
    """Bounded in-memory limiter: at most max_keys users tracked (LRU), burst tokens,
    refilled at rate per second. Single-process only, which matches the one-worker
    deployment; a restart resets it."""

    def __init__(self, burst: float = 60.0, rate: float = 20.0, max_keys: int = 2048):
        self._burst, self._rate, self._max = float(burst), float(rate), int(max_keys)
        self._state: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def take(self, key, now: float | None = None) -> float:
        """Return 0.0 if allowed, else seconds until a token is available."""
        now = time.monotonic() if now is None else now
        with self._lock:
            tokens, stamp = self._state.pop(key, (self._burst, now))
            tokens = min(self._burst, tokens + max(0.0, now - stamp) * self._rate)
            wait = 0.0
            if tokens >= 1.0:
                tokens -= 1.0
            else:
                wait = (1.0 - tokens) / self._rate
            self._state[key] = (tokens, now)
            while len(self._state) > self._max:
                self._state.popitem(last=False)
            return wait


# ── receiver state (replaceable by tests) ───────────────────────────────────

class _State:
    lock = threading.Lock()
    settings = None
    loaded = False
    replay: ia.ReplayStore | None = None
    buckets = Buckets()
    clock: Callable[[], int] | None = None  # tests only; production uses the system clock


STATE = _State()


def _load_settings():
    with STATE.lock:
        if not STATE.loaded:
            STATE.settings = ia.settings_from_config()
            STATE.loaded = True
        if STATE.replay is None:
            STATE.replay = ia.ReplayStore()
        return STATE.settings, STATE.replay


def reset_state() -> None:
    """Drop cached settings (tests and config reloads)."""
    with STATE.lock:
        STATE.settings, STATE.loaded, STATE.replay = None, False, None
        STATE.buckets = Buckets()


# ── dispatch ────────────────────────────────────────────────────────────────

bp = Blueprint("integration_v1", __name__)


class _RawPath(BaseConverter):
    """Matches anything after the prefix, including empty segments and a leading slash,
    so every malformed alias reaches dispatch() and gets the envelope instead of a
    redirect or the global login redirect. Routing never decides anything: dispatch()
    works from the raw target only."""
    regex = ".*"
    part_isolating = False


@bp.record_once
def _register_converter(state):
    state.app.url_map.converters["rawpath"] = _RawPath


def _raw_target() -> str | None:
    raw = request.environ.get("RAW_URI")
    if not isinstance(raw, str) or not raw.startswith(PREFIX):
        return None  # missing, or absolute-form / foreign: never reconstructed
    return raw


def _read_body() -> bytes:
    length = request.headers.get("Content-Length")
    if length is not None and length.isascii() and length.isdigit() \
            and len(length) <= 12 and int(length) > ia.MAX_BODY_BYTES:
        raise ia.IntegrationError("bad_request", 400, "body too large")
    return request.stream.read(ia.MAX_BODY_BYTES + 1)


def _match(method: str, path: str):
    for route in ROUTES:
        found = route.pattern.match(path)
        if found and method in route.methods:
            return route, found
    return None, None


@bp.route(PREFIX, defaults={"rest": ""}, methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS", "PUT", "PATCH"],
          strict_slashes=False, merge_slashes=False, provide_automatic_options=False)
@bp.route(PREFIX + "/", defaults={"rest": ""}, methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS", "PUT", "PATCH"],
          strict_slashes=False, merge_slashes=False, provide_automatic_options=False)
@bp.route(PREFIX + "/<rawpath:rest>", methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS", "PUT", "PATCH"],
          strict_slashes=False, merge_slashes=False, provide_automatic_options=False)
def dispatch(rest: str):  # noqa: ARG001  (routing is by the raw target, never by `rest`)
    try:
        return _dispatch()
    except ia.IntegrationError as exc:
        extra = {"Retry-After": "1"} if exc.status in (429, 503) and exc.retryable else None
        return fail(exc.code, exc.status, exc.message, exc.retryable, extra)
    except (BadRequest, RequestEntityTooLarge):
        return fail("bad_request", 400, "invalid request body")
    except Exception as exc:  # noqa: BLE001
        log.error("integration request failed (%s)", type(exc).__name__)
        return fail("internal_error", 500, "internal error")


def _dispatch() -> Response:
    method = request.method
    if method not in ALLOWED_METHODS:
        return fail("method_not_allowed", 405, "method not allowed",
                    extra={"Allow": ", ".join(ALLOWED_METHODS)})
    try:
        settings, replay = _load_settings()
    except (ValueError, OSError) as exc:
        log.error("integration settings invalid (%s)", type(exc).__name__)
        return fail("integration_unavailable", 503, "temporarily unavailable", True)
    if settings is None:
        return not_found()  # disabled looks exactly like an unknown route
    raw = _raw_target()
    if raw is None:
        return fail("raw_target_unavailable", 503, "temporarily unavailable", True)
    ia.canonical_target(raw, None, strict_raw=True)  # 400 on any alias or malformed form
    route, found = _match(method, raw.split("?", 1)[0])
    if route is None:
        return not_found()
    vr = ia.verify_request(
        role=route.role, method=method, raw_target=raw, body=_read_body(),
        headers=list(request.headers.items()), required_scope=route.scope,
        allowed_query_keys=route.keys, settings=settings, replay=replay,
        now=STATE.clock() if STATE.clock else None)
    if route.role == ia.VIEWER:
        wait = STATE.buckets.take(vr.user["id"])
        if wait > 0:
            return fail("rate_limited", 429, "too many requests", True,
                        {"Retry-After": str(max(1, int(wait + 0.999)))})
    handler = _HANDLERS[route.handler]
    return handler(vr, found)


# ── handlers ────────────────────────────────────────────────────────────────

def _unqualified(vr, found) -> Response:  # noqa: ARG001
    return fail("capability_unqualified", 503, "capability is not qualified", False)


_NAME_OK = re.compile(r"^[^\x00-\x1f\x7f]{1,64}$")


def _display_name(user: dict) -> str:
    candidate = user.get("display_name")
    if isinstance(candidate, str) and _NAME_OK.fullmatch(candidate.strip() or "\x00"):
        return candidate.strip()
    return str(user.get("username") or "")[:64]


def _monthly_used(user_id: int) -> int:
    """UTC calendar-month request count, denied excluded: the same rule request intent
    admission uses for its quota check."""
    import db
    with db._connect() as conn:
        return int(conn.execute(
            """SELECT COUNT(*) FROM user_requests
               WHERE user_id=? AND status <> 'denied'
                 AND created_at >= strftime('%Y-%m-01 00:00:00','now')""",
            (user_id,)).fetchone()[0])


def _me(vr, found) -> Response:  # noqa: ARG001
    import db
    user = db.get_user(vr.user["id"])
    if not user or not user.get("enabled"):
        raise ia.IntegrationError("disabled", 403, "account disabled")
    admin = user.get("role") == "admin"
    quota = int(user.get("quota_monthly") or 0)
    limit = quota if quota > 0 and not admin else None
    used = _monthly_used(user["id"])
    return ok({
        "viewer": {"id": user["id"], "display_name": _display_name(user)},
        "policy": {
            "request_approval": "automatic" if admin or user.get("auto_approve") else "required",
            "monthly_quota": {"limit": limit, "used": used,
                              "remaining": None if limit is None else max(0, limit - used)},
        },
        "operations": _operations(user),
    })


def _capabilities(vr, found) -> Response:  # noqa: ARG001
    operations = _operations(vr.user)
    return ok({"operations": operations, "limits": dict(LIMITS),
               "incomplete": sorted(set(OPERATION_NAMES) - set(operations))})


def _operations(user):
    supported = catalog.operations(user)
    supported.update(personalization.operations(user["id"], metadata_ready="people.read" in supported))
    supported.update(watchlist.operations(user["id"], metadata_ready="catalog.search" in supported))
    if _request_writes_ready():
        supported.add("requests.write")
    return [name for name in OPERATION_NAMES if name in supported]


def _follows_read(vr, found):
    return ok(personalization.list_saved_people(vr.user["id"]))


def _follows_write(vr, found):
    return ok(personalization.mutate_saved_person(vr.user["id"], vr.method, int(found.group(1)),
                                                vr.body, vr.idempotency_key, vr.body_sha256))


def _watchlist_read(vr, found):
    params = _query(vr.target)
    limit, before = 50, None
    if "limit" in params:
        if not _LIMIT_RE.fullmatch(params["limit"]) or int(params["limit"]) > LIST_MAX:
            raise ia.IntegrationError("bad_request", 400, "invalid limit")
        limit = int(params["limit"])
    if "before_id" in params:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", params["before_id"]) \
                or int(params["before_id"]) > 9223372036854775807:
            raise ia.IntegrationError("bad_request", 400, "invalid cursor")
        before = int(params["before_id"])
    if not watchlist_overlay.check_selection(vr.user["id"])["ready"]:
        return _unqualified(vr, found)
    return ok(watchlist_overlay.list_selected(vr.user["id"], limit=limit, before_id=before))


def _watchlist_write(vr, found):
    # Historical replay is independent of current metadata/source readiness and
    # cannot repeat an old mutation against newer native membership.
    try:
        replay = personalization.replay_lookup(vr.user["id"], "watchlist", vr.method,
                                               vr.body, vr.idempotency_key)
    except ia.IntegrationError as error:
        # Preserve the unqualified-source boundary. An owner without a selected
        # source has no newly active write contract, including for an empty body.
        if error.status == 400 and not watchlist_overlay.check_selection(vr.user["id"])["ready"]:
            return _unqualified(vr, found)
        raise
    if replay is not None:
        return ok(replay)
    if not watchlist_overlay.check_selection(vr.user["id"])["ready"]:
        return _unqualified(vr, found)
    return ok(watchlist.mutate(vr.user["id"], vr.method, vr.body,
                              vr.idempotency_key, vr.body_sha256))


def _catalog_handler(operation):
    def handler(vr, found):
        return ok(catalog.execute(operation, vr.target, vr.user, found.groups()))
    return handler


def _query(target: str) -> dict:
    """Canonical target query as a dict. Repeats and bad shapes were already refused."""
    if "?" not in target:
        return {}
    return dict(pair.split("=", 1) for pair in target.split("?", 1)[1].split("&"))


_LIMIT_RE = re.compile(r"^[1-9][0-9]{0,2}$")
_BEFORE_RE = re.compile(r"^[1-9][0-9]{0,15}$")


def _public_receipt(receipt: dict) -> dict:
    out = {"request_id": receipt["request_id"], "media": receipt["media"],
           "scope": receipt["scope"], "request_status": receipt["request_status"],
           "processing": receipt["processing"], "availability": dict(UNKNOWN_AVAILABILITY)}
    if receipt.get("outcome") in ("created", "existing_request"):
        out["outcome"] = receipt["outcome"]
    return out


def _requests_list(vr, found) -> Response:  # noqa: ARG001
    import request_intents
    params = _query(vr.target)
    limit = 50
    if "limit" in params:
        if not _LIMIT_RE.fullmatch(params["limit"]) or int(params["limit"]) > LIST_MAX:
            raise ia.IntegrationError("bad_request", 400, "invalid limit")
        limit = int(params["limit"])
    before = None
    if "before_id" in params:
        if not _BEFORE_RE.fullmatch(params["before_id"]):
            raise ia.IntegrationError("bad_request", 400, "invalid cursor")
        before = int(params["before_id"])
    try:
        rows = request_intents.list_for_user(vr.user["id"], limit + 1, before)
    except request_intents.IntentError as exc:
        if exc.status == 403:
            raise ia.IntegrationError("disabled", 403, "account disabled") from None
        raise ia.IntegrationError("bad_request", 400, "invalid cursor") from None
    more = len(rows) > limit
    items = [_public_receipt(r) for r in rows[:limit]]
    return ok({"items": items, "next_before_id": items[-1]["request_id"] if more else None})


def _requests_get(vr, found) -> Response:
    import request_intents
    try:
        receipt = request_intents.get(vr.user["id"], int(found.group(1)))
    except request_intents.IntentError as exc:
        if exc.status == 403:
            raise ia.IntegrationError("disabled", 403, "account disabled") from None
        receipt = None
    return ok(_public_receipt(receipt)) if receipt else not_found()


# The function that starts the work for an approved request. app.py sets the one
# the web UI uses, so a request made through the receiver runs exactly like one
# made there. Without it, or with the switch off, the route stays unqualified.
REQUEST_DISPATCHER = None


def _request_writes_ready() -> bool:
    import config
    return REQUEST_DISPATCHER is not None and bool(getattr(config, "INTEGRATION_REQUEST_WRITES", False))


def _refuse_remapped_show(media: dict) -> None:
    """Admission resolves a show by its own catalog id and numbering. The native executor
    reads seasons through a remapping layer that, for a few shows, continues into another
    catalog id. For such a show the two would disagree about what was requested, so the
    request is refused here instead of starting work on a title admission never resolved."""
    import request_intents
    import tmdb
    if media["type"] == "tv" and tmdb._season_location(media["tmdb_id"], 999)[0] != media["tmdb_id"]:
        raise request_intents.IntentError("unsupported_scope", 422, "this show cannot be requested here yet")


def _requests_write(vr, found) -> Response:
    """Admit one request for the linked user with the authority that user has in the
    web UI: the same approval rule, the same executor, plus the monthly quota."""
    import intent_metadata
    import native_request_dispatch
    import request_intents
    if not _request_writes_ready():
        return _unqualified(vr, found)
    user_id, key = vr.user["id"], vr.idempotency_key
    fresh = False
    try:
        # Replays and repeats answer from the database, before any catalog call. A new
        # key for an existing request is bound to it there, so it stays a real key.
        receipt = request_intents.replay_lookup(user_id, vr.body, key)
        if receipt is None:
            wanted = request_intents.normalize_payload(vr.body)
            request_intents.native_scope(wanted["scope"], "1970-01-01")
            _refuse_remapped_show(wanted["media"])
            receipt = request_intents.coalesce(user_id, vr.body, key, vr.body_sha256)
        if receipt is None:
            # A user already over quota is refused before the catalog lookups, not after.
            request_intents.quota_preflight(user_id, native=True)
            resolved = intent_metadata.resolve(vr.body)
            receipt = request_intents.admit_resolved(user_id, vr.body, key, resolved, native=True,
                                                     raw_sha256=vr.body_sha256)
            # A same-key call that lost the race reads the winner's stored 'created'; it made
            # nothing, so it answers 200 and starts nothing.
            fresh = receipt["outcome"] == "created" and not receipt.get("replayed")
    except (request_intents.IntentError, intent_metadata.MetadataError) as exc:
        if exc.status == 403:
            raise ia.IntegrationError("disabled", 403, "account disabled") from None
        if exc.status == 404:
            raise ia.IntegrationError("unresolved_metadata", 422, "title or scope not found") from None
        if exc.status >= 500:
            raise ia.IntegrationError("metadata_unavailable", 503, "temporarily unavailable", True) from None
        if exc.status not in (400, 409, 422, 429):
            raise
        code = exc.code if exc.code in ("idempotency_conflict", "quota_exceeded",
                                        "unsupported_scope", "conflict") else \
            {400: "bad_request", 409: "conflict", 422: "unresolved_metadata", 429: "quota_exceeded"}[exc.status]
        raise ia.IntegrationError(code, exc.status, "request not accepted",
                                  exc.code == "conflict") from None
    # Only the call that created the request starts it. A replay never does: an
    # admin retries a request whose first handoff did not happen.
    if fresh and receipt["request_status"] == "approved":
        try:
            native_request_dispatch.run(receipt["request_id"], REQUEST_DISPATCHER)
        except Exception as exc:  # noqa: BLE001  the request is stored; an admin can retry it
            log.warning("request %s admitted but not dispatched (%s)",
                        receipt["request_id"], type(exc).__name__)
        try:
            current = request_intents.get(user_id, receipt["request_id"])
        except request_intents.IntentError:
            # The request is committed. An owner disabled since then changes no stored fact, so
            # the admission receipt stands rather than turning a created request into an error.
            current = None
        if current is not None:
            current["outcome"] = "created"
            receipt = current
    return ok(_public_receipt(receipt), 201 if fresh else 200)


_HANDLERS = {"me": _me, "capabilities": _capabilities, "requests_list": _requests_list,
             "requests_get": _requests_get, "unqualified": _unqualified,
             "requests_write": _requests_write,
             "follows_read": _follows_read, "follows_write": _follows_write}
_HANDLERS.update({"watchlist_read": _watchlist_read, "watchlist_write": _watchlist_write})
_HANDLERS.update({operation: _catalog_handler(operation) for operation in catalog.CATALOG_OPERATIONS})
