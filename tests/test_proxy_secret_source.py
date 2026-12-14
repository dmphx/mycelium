"""auth: where the proxy sign-in secret comes from, and that an unusable one is loud.

An unreadable secret file refuses every proxy sign-in. Refusing silently looked the
same as a client that sent no identity, so a deployment whose file the app could
not read (root-only file, app running as another user) had a dead feature and no log.
"""
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import auth  # noqa: E402

SECRET = "s" * 40


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_SECRET", raising=False)
    monkeypatch.delenv("TRUSTED_PROXY_SECRET_FILE", raising=False)
    monkeypatch.setattr(auth, "_proxy_secret_complaint", [0.0])


def errors(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and r.name == "auth"]


def test_a_file_is_read_on_every_call_and_stripped(tmp_path, monkeypatch, caplog):
    path = tmp_path / "secret"
    path.write_text(SECRET + "\n")
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "e" * 40)   # the file wins
    assert auth._proxy_secret() == SECRET
    path.write_text("n" * 40)
    assert auth._proxy_secret() == "n" * 40 and not errors(caplog)


@pytest.mark.parametrize("make,why", [
    (lambda p: None, "FileNotFoundError"),
    (lambda p: p.mkdir(), "IsADirectoryError"),
    (lambda p: p.write_bytes(b"\xff" * 40), "UnicodeDecodeError"),
    (lambda p: p.write_text("short"), "shorter than 32"),
    (lambda p: p.write_text(""), "shorter than 32"),
])
def test_an_unusable_file_is_refused_and_logged_without_its_content(tmp_path, monkeypatch, caplog, make, why):
    path = tmp_path / "secret"
    make(path)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)   # never a fallback for a named file
    with caplog.at_level(logging.ERROR, logger="auth"):
        assert auth._proxy_secret() == ""
    (message,) = errors(caplog)
    assert why in message and "every proxy sign-in is refused" in message
    assert "short" not in message.replace("shorter", "") and SECRET not in message


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_a_file_the_app_user_cannot_read_is_logged(tmp_path, monkeypatch, caplog):
    path = tmp_path / "secret"
    path.write_text(SECRET)
    path.chmod(0)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    with caplog.at_level(logging.ERROR, logger="auth"):
        assert auth._proxy_secret() == ""
    assert "PermissionError" in errors(caplog)[0]


def test_no_secret_at_all_is_logged_and_the_log_is_throttled(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    with caplog.at_level(logging.ERROR, logger="auth"):
        for _ in range(50):
            assert auth._proxy_secret() == ""
        assert len(errors(caplog)) == 1 and "neither TRUSTED_PROXY_SECRET_FILE nor" in errors(caplog)[0]
        clock[0] += 61
        auth._proxy_secret()
    assert len(errors(caplog)) == 2


def test_the_environment_value_is_used_when_no_file_is_named(monkeypatch, caplog):
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "  " + SECRET + " ")
    assert auth._proxy_secret() == SECRET and not errors(caplog)


def test_a_file_too_long_to_read_whole_is_refused_not_cut(tmp_path, monkeypatch, caplog):
    path = tmp_path / "secret"
    path.write_text("a" * 4096)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET_FILE", str(path))
    assert auth._proxy_secret() == "a" * 4096 and not errors(caplog)
    path.write_text("a" * 4097)
    assert auth._proxy_secret() == "" and "longer than 4096" in errors(caplog)[0]


def test_an_environment_value_that_is_not_text_is_refused_and_named(monkeypatch, caplog):
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", "\udcff" * 40)      # how a non-UTF-8 byte arrives from the environment
    assert auth._proxy_secret() == ""
    assert "not valid UTF-8" in errors(caplog)[0] and "\udcff" not in errors(caplog)[0]


def _asked(path, sent=None):
    import flask
    headers = {} if sent is None else {"X-Mycelium-Proxy-Secret": sent}
    with flask.Flask("probe").test_request_context(path, headers=headers):
        return auth._proxy_identity_allowed()


def test_with_no_usable_secret_nothing_is_allowed_whatever_is_sent(tmp_path, monkeypatch):
    """The comparison alone would accept an empty header against an empty secret."""
    for value in (None, "", "   ", "r" * 31):
        monkeypatch.delenv("TRUSTED_PROXY_SECRET", raising=False)
        if value is not None:
            monkeypatch.setenv("TRUSTED_PROXY_SECRET", value)
        for sent in (None, "", " ", "r" * 31, "g" * 40):
            assert _asked("/ui/api/session", sent) is False, (value, sent)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
    assert _asked("/ui/api/session", SECRET) is True
    assert _asked("/ui/api/session", SECRET[:-1]) is False and _asked("/ui/api/session") is False


@pytest.mark.parametrize("path", ["/webhook", "/webhook/x", "/torbox-webhook", "/health", "/health/discord/v1/summary",
                                  "/healthz", "/stream/t", "/spore-stream/t", "/spore-nfs/tree", "/assets/a.js", "/static/a.css"])
def test_paths_that_unauthenticated_routers_forward_never_carry_identity(monkeypatch, path):
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
    assert _asked(path, SECRET) is False
    assert _asked("/ui/api/session", SECRET) is True          # the same request elsewhere is allowed


def test_the_path_rule_is_a_whole_segment_match(monkeypatch):
    """/webhookx is not /webhook: it is not a public path, so it stays behind the login like any other."""
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
    for path in ("/webhookx", "/healthcheck", "/streams", "/ui/webhook"):
        assert _asked(path, SECRET) is True, path


def test_the_secret_is_compared_in_constant_time_on_bytes(monkeypatch):
    import hmac
    calls, real = [], hmac.compare_digest
    monkeypatch.setattr(auth.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b))
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
    assert _asked("/ui/api/session", SECRET) is True and _asked("/ui/api/session", "é" * 40) is False
    assert calls == [(SECRET.encode(), SECRET.encode()), (("é" * 40).encode(), SECRET.encode())]


class _Settings:
    """Only what _proxy_user asks for; whatever another test file left in auth.settings does not matter."""
    @staticmethod
    def get(key, default=None):
        return {"TRUSTED_PROXY_AUTH": True, "TRUSTED_PROXY_USER_HEADER": "X-User"}.get(key, default)


def test_one_request_decides_once_even_if_the_secret_changes_meanwhile(monkeypatch):
    import flask
    monkeypatch.setattr(auth, "settings", _Settings())
    monkeypatch.setattr(auth, "_ip_in_trusted", lambda addr: True)
    import config
    monkeypatch.setattr(config, "TRUSTED_PROXY_AUTH_HOSTS", "", raising=False)
    monkeypatch.setattr(config, "TRUSTED_PROXY_IDENTITY_NAMESPACE", "", raising=False)
    monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
    app = flask.Flask("probe")
    headers = {"X-User": "someone", "X-Mycelium-Proxy-Secret": SECRET}
    with app.test_request_context("/ui/api/session", headers=headers):
        assert auth._proxy_user() == "someone"
        monkeypatch.setenv("TRUSTED_PROXY_SECRET", "n" * 40)        # rotated mid-request
        assert auth._proxy_user() == "someone"
    with app.test_request_context("/ui/api/session", headers=headers):
        assert auth._proxy_user() is None                           # the next request sees the new secret
        monkeypatch.setenv("TRUSTED_PROXY_SECRET", SECRET)
        assert auth._proxy_user() is None
    # The answer belongs to the request, not to an application context that spans several.
    with app.app_context():
        with app.test_request_context("/ui/api/session", headers=headers):
            assert auth._proxy_user() == "someone"
        with app.test_request_context("/ui/api/session", headers={"X-User": "someone"}):
            assert auth._proxy_user() is None
        with app.test_request_context("/ui/api/session", headers={**headers, "X-User": "other"}):
            assert auth._proxy_user() == "other"


def test_the_secret_is_not_read_for_a_request_the_cheaper_rules_already_refuse(monkeypatch):
    """Wrong host or an address that is not the proxy: refused before the secret file is opened."""
    import flask
    import config
    monkeypatch.setattr(auth, "settings", _Settings())
    monkeypatch.setattr(config, "TRUSTED_PROXY_AUTH_HOSTS", "admin.example", raising=False)
    monkeypatch.setattr(config, "TRUSTED_PROXY_IDENTITY_NAMESPACE", "", raising=False)
    read = []
    monkeypatch.setattr(auth, "_proxy_secret", lambda: read.append(1) or SECRET)
    app = flask.Flask("probe")
    headers = {"X-User": "someone", "X-Mycelium-Proxy-Secret": SECRET}
    monkeypatch.setattr(auth, "_ip_in_trusted", lambda addr: True)
    with app.test_request_context("/ui/api/session", headers=headers, base_url="https://other.example"):
        assert auth._proxy_user() is None and read == []
    monkeypatch.setattr(auth, "_ip_in_trusted", lambda addr: False)
    with app.test_request_context("/ui/api/session", headers=headers, base_url="https://admin.example"):
        assert auth._proxy_user() is None and read == []
    monkeypatch.setattr(auth, "_ip_in_trusted", lambda addr: True)
    with app.test_request_context("/ui/api/session", headers=headers, base_url="https://admin.example"):
        assert auth._proxy_user() == "someone" and read == [1]

