"""Dashboard authentication.

Two flavours, both opt-in:

1. Built-in session login. AUTH_USERNAME + a scrypt-hashed AUTH_PASSWORD.
   The wizard collects a plain password and immediately hashes it; the
   plain value is wiped from settings after the hash lands.

2. Reverse-proxy header trust. If you already run Authelia, Authentik,
   Traefik forward-auth or similar in front of Mycelium, set
   TRUSTED_PROXY_AUTH=true and the user from the configured header is
   accepted as authenticated. A network whitelist guards against
   header spoofing from non-proxy clients.

Webhook, /health and /healthz stay unauthenticated so external systems
(Seerr, Synology Container Manager) keep working.
/metrics requires an admin session or a valid METRICS_TOKEN header.
/dav uses HTTP Basic Auth against the Mycelium user database.
/stream/ uses token-based access (token embedded in .strm files).
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets

from flask import jsonify, redirect, request, session, url_for

import settings

log = logging.getLogger(__name__)

def _compat_route() -> bool:
    """Exact Seerr-compat paths authenticate themselves (X-Api-Key) in their blueprint."""
    try:
        import seerr_compat
    except Exception:
        return False
    return seerr_compat.is_enabled() and bool(seerr_compat.ROUTE_RE.match(request.path))


_PUBLIC_PATHS = (
    "/webhook",
    "/torbox-webhook",
    "/health",
    "/healthz",
    "/login",
    "/login/oidc",
    "/oidc/callback",
    "/logout",
    "/stream/",
    "/spore-stream/",
    "/assets",
    "/static",
)


# ─────────────────────────────────────────────────────────────────────────────
# Password hashing
# ─────────────────────────────────────────────────────────────────────────────

def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.scrypt(pw.encode(), salt=salt.encode(), n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt}${h.hex()}"


def _verify_hashed(pw: str, stored: str) -> bool:
    try:
        _, salt, hash_hex = stored.split("$", 2)
        expected = hashlib.scrypt(pw.encode(), salt=salt.encode(),
                                   n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(expected.hex(), hash_hex)
    except Exception:
        return False


def _verify_password(pw: str) -> bool:
    hashed = settings.get("AUTH_PASSWORD_HASH", "")
    if hashed and hashed.startswith("scrypt$"):
        return _verify_hashed(pw, hashed)
    # First-run fallback: AUTH_PASSWORD stored as plain. If it matches, upgrade.
    plain = settings.get("AUTH_PASSWORD", "")
    if plain and hmac.compare_digest(pw, plain):
        settings.set("AUTH_PASSWORD_HASH", hash_password(pw))
        settings.set("AUTH_PASSWORD", None)
        log.info("AUTH_PASSWORD upgraded to scrypt hash")
        return True
    return False


def set_password(pw: str) -> None:
    """Public helper used by the setup wizard / settings UI."""
    settings.set("AUTH_PASSWORD_HASH", hash_password(pw))
    settings.set("AUTH_PASSWORD", None)


# ─────────────────────────────────────────────────────────────────────────────
# Reverse-proxy header trust
# ─────────────────────────────────────────────────────────────────────────────

def _ip_in_trusted(remote: str | None) -> bool:
    if not remote:
        return False
    networks_raw = settings.get("TRUSTED_PROXY_NETWORKS", "127.0.0.1/32")
    if isinstance(networks_raw, list):
        nets = networks_raw
    else:
        nets = [n.strip() for n in (networks_raw or "").split(",") if n.strip()]
    try:
        ip = ipaddress.ip_address(remote)
    except ValueError:
        return False
    for n in nets:
        try:
            if ip in ipaddress.ip_network(n, strict=False):
                return True
        except ValueError:
            continue
    return False


def rate_limit_key() -> str:
    """Limiter key: X-Real-IP only when the direct peer is a trusted proxy
    (and the header is a valid IP), otherwise the socket address."""
    peer = request.remote_addr or "unknown"
    if _ip_in_trusted(peer):
        real = (request.headers.get("X-Real-IP") or "").strip()
        try:
            return str(ipaddress.ip_address(real))
        except ValueError:
            pass
    return peer


# Paths any router may forward without signing the user in: webhooks, health
# checks, players and static files. An identity header is never honoured there,
# whatever else the request carries.
_NO_PROXY_IDENTITY_PATHS = ("/webhook", "/torbox-webhook", "/health", "/healthz", "/stream",
                            "/spore-stream", "/spore-nfs", "/assets", "/static")
_PROXY_SECRET_MIN_LENGTH = 32


_proxy_secret_complaint = [0.0]


def _proxy_secret_unusable(why: str) -> str:
    """Proxy sign-in is configured but cannot work. Say so, at most once a minute, and never the value."""
    import time
    now = time.monotonic()
    if now - _proxy_secret_complaint[0] >= 60 or not _proxy_secret_complaint[0]:
        _proxy_secret_complaint[0] = now
        log.error("TRUSTED_PROXY_AUTH is on but the proxy secret is unusable (%s): "
                  "every proxy sign-in is refused until it is fixed", why)
    return ""


def _proxy_secret() -> str:
    """The value only the authenticating router knows. Read from a file when one is named.

    An unreadable, empty or short secret refuses every proxy sign-in, and is
    logged: a silent refusal looks the same as a client that sent no identity.
    """
    import os
    path = os.environ.get("TRUSTED_PROXY_SECRET_FILE", "")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                secret = handle.read(4097)
        except (OSError, UnicodeDecodeError) as error:
            return _proxy_secret_unusable(f"cannot read TRUSTED_PROXY_SECRET_FILE: {type(error).__name__}")
        if len(secret) > 4096:      # never compare against a silently cut value
            return _proxy_secret_unusable("TRUSTED_PROXY_SECRET_FILE is longer than 4096 characters")
        secret = secret.strip()
    else:
        secret = os.environ.get("TRUSTED_PROXY_SECRET", "").strip()
        if not secret:
            return _proxy_secret_unusable("neither TRUSTED_PROXY_SECRET_FILE nor TRUSTED_PROXY_SECRET is set")
    if len(secret) < _PROXY_SECRET_MIN_LENGTH:
        return _proxy_secret_unusable(f"shorter than {_PROXY_SECRET_MIN_LENGTH} characters")
    try:
        secret.encode("utf-8")      # an environment value can carry bytes that are not text
    except UnicodeEncodeError:
        return _proxy_secret_unusable("not valid UTF-8")
    return secret


def _proxy_identity_allowed() -> bool:
    """Whether this request may carry a proxy identity at all.

    The proxy's address proves only that the request came through the proxy,
    not through the router that authenticated the user: a router without
    forward-auth passes a client's own X-...-Username header along from the
    same address. So the authenticating router adds a secret header, after
    removing any copy the client sent, and the identity is honoured only with
    it. With no secret configured, or a short one, it is never honoured.
    """
    import os
    path = request.path
    for prefix in _NO_PROXY_IDENTITY_PATHS:
        if path == prefix or path.startswith(prefix + "/"):
            return False
    secret = _proxy_secret()
    if not secret:
        return False
    sent = request.headers.get(os.environ.get("TRUSTED_PROXY_SECRET_HEADER", "X-Mycelium-Proxy-Secret")) or ""
    return hmac.compare_digest(sent.encode("utf-8", "surrogatepass"), secret.encode("utf-8"))


def _proxy_user() -> str | None:
    """The proxy's user for this request, decided once.

    One request asks more than once (to sign in, then to find the account). The
    secret file is read at each decision, so two decisions in one request could
    differ if the file was replaced between them; the answer is kept for the
    request instead.
    """
    # Kept on the request itself, not on the application context, which can
    # outlive a request when a caller pushes one around several of them.
    kept = request.environ
    if "mycelium.proxy_user" not in kept:
        kept["mycelium.proxy_user"] = _decide_proxy_user()
    return kept["mycelium.proxy_user"]


def _decide_proxy_user() -> str | None:
    if not settings.get("TRUSTED_PROXY_AUTH", False):
        return None
    import config as _cfg
    allowed = [h.strip().lower() for h in (_cfg.TRUSTED_PROXY_AUTH_HOSTS or "").split(",") if h.strip()]
    if allowed and (request.host or "").split(":")[0].lower() not in allowed:
        return None
    if not _ip_in_trusted(request.remote_addr):
        return None
    # Last of the cheap refusals: this one may open the secret file.
    if not _proxy_identity_allowed():
        return None
    if _cfg.TRUSTED_PROXY_IDENTITY_NAMESPACE and not request.headers.get(_cfg.TRUSTED_PROXY_SUBJECT_HEADER):
        return None
    header = settings.get("TRUSTED_PROXY_USER_HEADER", "X-Forwarded-User")
    return request.headers.get(header) or None


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def is_enabled() -> bool:
    """Whether auth-gating is active.

    Returns False ONLY when INSECURE_ALLOW_ANON is explicitly true (legacy
    single-user mode, every caller treated as admin). Otherwise returns True;
    the startup gate in app.py guarantees at least one auth method
    (AUTH_ENABLED, OIDC_ENABLED, or TRUSTED_PROXY_AUTH) is configured before
    the process is allowed to start.
    """
    if settings.get("INSECURE_ALLOW_ANON", False):
        return False
    return True


def session_revoked() -> bool:
    """True (and the session is cleared) if the session belongs to a native
    user that has since been disabled or deleted. Legacy/proxy sessions with
    no user_id are unaffected."""
    uid = session.get("user_id")
    if not uid:
        return False
    try:
        import db
        u = db.get_user(uid)
    except Exception:
        session.clear()
        return True
    if u is None or not u.get("enabled"):
        session.clear()
        return True
    return False


def current_user() -> str | None:
    if not is_enabled():
        return None
    return session.get("user") or _proxy_user()


def current_user_record() -> dict | None:
    """Return the full users-table row for the active session, or None.

    The legacy single-user AUTH_USERNAME/AUTH_PASSWORD login explicitly sets
    session['role'] on success ('admin') and is honoured as-is. OIDC and
    trusted-proxy logins only set session['user'] with no role, so they are
    resolved (or auto-provisioned) against the real users table instead of
    being granted admin implicitly - the first user ever provisioned this way
    becomes admin (bootstrap), every subsequent one defaults to 'user'."""
    uid = session.get("user_id")
    if uid:
        import db
        u = db.get_user(uid)
        if u is None or not u.get("enabled"):
            # Deleted or disabled: never fall back to cookie-held role.
            session.clear()
            return None
        return u
    user = current_user()
    if not user:
        return None
    legacy_role = session.get("role")
    if legacy_role:
        # Legacy single-user AUTH_USERNAME/AUTH_PASSWORD login.
        return {"id": 0, "username": user, "role": legacy_role, "auto_approve": 1,
                "quota_monthly": 0, "enabled": 1, "webplayer_enabled": 1}
    # OIDC / trusted-proxy login: resolve or auto-provision a real DB user.
    import db
    import config as _cfg
    if _cfg.TRUSTED_PROXY_IDENTITY_NAMESPACE and _proxy_user():
        subject = request.headers.get(_cfg.TRUSTED_PROXY_SUBJECT_HEADER, "")
        if not subject or len(subject) > 512:
            return None
        u = db.provision_external_user("proxy", _cfg.TRUSTED_PROXY_IDENTITY_NAMESPACE,
            subject, user, "proxy$disabled", (settings.get("AUTH_USERNAME", "admin"),))
        if not u.get("enabled"):
            return None
        session["user_id"] = u["id"]
        session["user"] = u["username"]
        session["auth_source"] = "proxy"
        return u
    if _cfg.TRUSTED_PROXY_IDENTITY_NAMESPACE and session.get("auth_source") == "proxy":
        # A proxy sign-in is an identity by subject or it is nothing. It never
        # falls back to "whoever has this username", which could be another
        # person's native account.
        return None
    u = db.get_user_by_username(user)
    if u and db.has_external_identity(u["id"]):
        # A Jellyfin-linked account is never claimable by a proxy header name.
        return None
    if not u:
        # Bootstrap admin only during initial setup - once SETUP_COMPLETE is
        # set, deleting every user must not silently reopen an admin-grant
        # window for the next OIDC/proxy login.
        is_bootstrap = db.user_count() == 0 and not settings.get("SETUP_COMPLETE", False)
        role = "admin" if is_bootstrap else "user"
        new_id = db.create_user(user, "sso$disabled", role=role)
        u = db.get_user(new_id)
    if not u.get("enabled"):
        return None
    session["user_id"] = u["id"]
    db.touch_user_login(u["id"])
    return u


def is_admin() -> bool:
    # Auth disabled → single-user mode, full admin access.
    if not is_enabled():
        return True
    rec = current_user_record()
    return bool(rec and rec.get("role") == "admin")


def attempt_login(username: str, password: str) -> bool:
    """Authenticate against either the users table (multi-user) or the
    legacy single-user AUTH_USERNAME/AUTH_PASSWORD_HASH settings."""
    session.clear()
    # Try DB-backed user first
    try:
        import db
        u = db.get_user_by_username(username)
        if u and u.get("enabled") and u.get("password_hash", "").startswith("scrypt$"):
            if _verify_hashed(password, u["password_hash"]):
                session["user"] = u["username"]
                session["user_id"] = u["id"]
                session["role"] = u["role"]
                db.touch_user_login(u["id"])
                return True
    except Exception as exc:
        log.warning("DB user auth failed: %s", exc)

    # Legacy fallback
    expected_user = settings.get("AUTH_USERNAME", "admin") or "admin"
    if not hmac.compare_digest(username, expected_user):
        return False
    if _verify_password(password):
        session["user"] = expected_user
        session["role"] = "admin"
        session.pop("user_id", None)
        return True
    return False


def create_user_account(username: str, password: str, role: str = "user",
                         auto_approve: bool = False) -> int:
    import db
    if db.get_user_by_username(username):
        raise ValueError(f"User '{username}' already exists")
    return db.create_user(username, hash_password(password), role=role,
                          auto_approve=auto_approve)


def change_user_password(user_id: int, new_password: str) -> None:
    import db
    db.update_user(user_id, password_hash=hash_password(new_password))


def require_role(role: str):
    """Decorator: require a specific role (e.g. 'admin')."""
    def deco(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not is_enabled():
                return view(*args, **kwargs)
            rec = current_user_record()
            if not rec:
                if request.path.startswith("/ui/api/") or request.headers.get("Accept", "").startswith("application/json"):
                    return jsonify(error="unauthorized"), 401
                return redirect(url_for("login_view", next=request.path))
            if rec.get("role") != role and role != "user":
                return jsonify(error="forbidden"), 403
            return view(*args, **kwargs)
        return wrapped
    return deco


def require_auth(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not is_enabled():
            return view(*args, **kwargs)
        if _authenticated():
            return view(*args, **kwargs)
        # Not authenticated
        if request.path.startswith("/ui/api/") or request.headers.get("Accept", "").startswith("application/json"):
            return jsonify(error="unauthorized"), 401
        return redirect(url_for("login_view", next=request.path))
    return wrapped


def _authenticated() -> bool:
    """Only accept a session/header after it resolves to an enabled account."""
    try:
        if session.get("user") and current_user_record():
            return True
        session.clear()
        proxy_user = _proxy_user()
        if proxy_user:
            session["user"] = proxy_user
            session["auth_source"] = "proxy"
            if current_user_record():
                return True
    except Exception:
        log.warning("Authentication account lookup failed")
    session.clear()
    return False


def _enforce_basic_auth():
    """Return a 401 WWW-Authenticate challenge unless valid Basic Auth is provided."""
    header = request.headers.get("Authorization", "")
    if header.startswith("Basic "):
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            username, password = decoded.split(":", 1)
            import db as _db
            user = _db.get_user_by_username(username)
            if user and user.get("enabled") and _verify_hashed(password, user.get("password_hash", "")):
                return None
        except Exception:
            pass
    from flask import Response
    return Response(
        "Authentication required",
        status=401,
        headers={"WWW-Authenticate": 'Basic realm="Mycelium WebDAV"'},
    )


_ENCODED_SEPARATOR_RE = re.compile(r"%2f|%5c|%2e%2e|\\\\", re.IGNORECASE)


def _plain_public_path(path: str):
    """Allow a no-login path, or answer 404 when it hides a separator or a parent step.

    A proxy matches the request line as sent and gunicorn decodes it afterwards, so
    /webhook/..%2Fspore-nfs/tree passes a proxy rule for /webhook and reaches this
    hook as a path that still starts with a public prefix. No public route needs an
    encoded slash, an encoded or literal backslash, or a parent segment.
    """
    raw = request.environ.get("RAW_URI")
    target = raw.split("?", 1)[0] if isinstance(raw, str) else ""
    if _ENCODED_SEPARATOR_RE.search(target) or "\\" in path or ".." in path.split("/"):
        return "Not found", 404
    return None


_ORIGIN_FORM_RE = re.compile(r"/(?![/\\])")


def _origin_form_only():
    """Answer 404 unless the request line names a path the usual way: one leading slash.

    HTTP also allows "GET http://host/path", and servers tolerate "GET http:path",
    "GET path" and a doubled leading slash. Clients of this application send only the
    plain form, so proxies and this application always read the same path.

    gunicorn records the request line as RAW_URI, other servers as REQUEST_URI. Without
    either there is nothing to check, and the answer is 404 as well.
    """
    raw = request.environ.get("RAW_URI")
    if not isinstance(raw, str):
        raw = request.environ.get("REQUEST_URI")
    if not isinstance(raw, str) or not _ORIGIN_FORM_RE.match(raw):
        return "Not found", 404
    return None


_PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port",
                  "X-Forwarded-Server", "X-Real-Ip", "Forwarded", "Via")


def _spore_listing_is_internal():
    """Answer 404 for /spore-nfs/ when the request came through a proxy.

    The listing is for the spore-nfs process in this container and for maintenance
    jobs on the host. They connect straight to the application, so a request with a
    proxy's header is not one of theirs. A proxy that adds none of these headers is
    not recognised: do not give it a route to /spore-nfs/.
    """
    path = request.path
    if path != "/spore-nfs" and not path.startswith("/spore-nfs/"):
        return None
    if any(request.headers.get(name) is not None for name in _PROXY_HEADERS):
        return "Not found", 404
    return None


def install_before_request(app) -> None:
    """Apply auth as a before_request hook so every UI route is covered."""
    @app.before_request
    def _enforce():
        # The signed receiver reads the request line itself and answers 503 to
        # anything but its own origin-form paths, so its contract stays its own.
        receiver = request.endpoint == "integration_v1.dispatch"
        refused = (None if receiver else _origin_form_only()) or _spore_listing_is_internal()
        if refused is not None:
            return refused
        if not is_enabled():
            return None
        if request.endpoint == "integration_v1.dispatch":
            # Exact endpoint only: the signed-assertion receiver authenticates this
            # route itself and never reads the browser session.
            return None
        path = request.path
        if _compat_route():
            return None
        # Public paths are always allowed, but only when spelled plainly.
        for prefix in _PUBLIC_PATHS:
            if path == prefix or path.startswith(prefix + "/") or path == prefix.rstrip("/"):
                return _plain_public_path(path)
        if path.startswith("/stream/") or path.startswith("/spore-stream/") or path.startswith("/spore-nfs/"):
            return _plain_public_path(path)
        if path.startswith("/dav"):
            return _enforce_basic_auth()
        # First-run setup wizard: when no users exist yet, allow /setup paths so
        # an admin can be created. /setup/save and /setup/create-admin enforce
        # their own checks once the first user exists.
        if path.startswith("/setup"):
            try:
                import db as _db
                if _db.user_count() == 0:
                    return None
            except Exception:
                pass
        if _authenticated():
            return None
        if path.startswith("/ui/api/") or request.headers.get("Accept", "").startswith("application/json"):
            return jsonify(error="unauthorized"), 401
        if path.startswith("/admin"):
            return redirect(url_for("login_view", next=path))
        return redirect("/login?next=" + path)
