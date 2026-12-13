"""auth: a no-login path is served only when the request line spells it plainly.

A proxy matches the path as sent; gunicorn decodes it before Flask routes it. So
/webhook/..%2Fspore-nfs/tree passes a proxy rule for /webhook, and /%2Fspore-nfs/tree
passes a proxy rule that excludes /spore-nfs. This hook is the last place that sees
both the decoded path and the request line (RAW_URI).
"""
import os
import sys

import pytest
from flask import Flask

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import auth  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test"
    monkeypatch.setattr(auth, "is_enabled", lambda: True)
    monkeypatch.setattr(auth, "_authenticated", lambda: False)
    monkeypatch.setattr(auth, "_compat_route", lambda: False)
    auth.install_before_request(app)

    @app.get("/login")
    def login_view():
        return "login"

    @app.route("/<path:subpath>", methods=["GET", "POST"])
    def anything(subpath):
        return "served " + subpath

    return app.test_client()


def ask(client, raw, decoded=None):
    """Send the decoded path the way gunicorn would, with the request line in RAW_URI."""
    from urllib.parse import unquote
    path = decoded if decoded is not None else unquote(raw.split("?", 1)[0])
    return client.get(path, environ_overrides={"RAW_URI": raw})


@pytest.mark.parametrize("raw", [
    "/webhook/..%2Fspore-nfs/tree",
    "/webhook/..%2fspore-nfs/tree",
    "/webhook/%2E%2E%2Fspore-nfs/tree",
    "/webhook/%2e%2e/spore-nfs/tree",
    "/health%2F..%2Fui",
    "/stream/..%2Fspore-nfs/tree",
    "/stream/..%5Cui",
    "/stream/..%5cui",
    "/spore-stream/..%2Fspore-nfs/tree",
    "/spore-stream/0123456789abcdef%2Fx",
    "/spore-nfs/tree%2F..%2Ftree",
    "/assets/..%2F..%2Fui/api/virtual-items",
    "/webhook/..%2Fspore-nfs/tree?next=/",
])
def test_an_encoded_separator_or_parent_step_on_a_public_path_is_not_found(client, raw):
    response = ask(client, raw)
    assert response.status_code == 404 and b"served" not in response.data


@pytest.mark.parametrize("path", ["/webhook/../spore-nfs/tree", "/stream/..", "/stream/a\\b", "/health/../ui"])
def test_a_decoded_parent_step_or_backslash_is_not_found_even_without_a_request_line(client, path):
    response = client.get(path)
    assert response.status_code == 404 and b"served" not in response.data


@pytest.mark.parametrize("raw", [
    "/webhook", "/webhook/seerr", "/health", "/healthz", "/stream/0123456789abcdef",
    "/spore-stream/0123456789abcdef", "/spore-nfs/tree", "/assets/app.1.2.js", "/assets/a%2Eb.js",
    "/stream/0123456789abcdef/hls/x/master.m3u8", "/webhook?next=%2F", "/stream/a..b",
])
def test_plain_public_paths_are_served(client, raw):
    response = ask(client, raw)
    assert response.status_code == 200 and response.data.startswith(b"served ")


def test_a_signed_in_path_keeps_its_usual_answer(client):
    """The refusal is for no-login paths; everything else still meets the login wall."""
    assert ask(client, "/ui/x%2Fy").status_code == 302
    assert ask(client, "/%2Fspore-nfs/tree").status_code == 302, "decodes to //spore-nfs/tree, which is not public"
    assert client.get("/ui/api/items", environ_overrides={"RAW_URI": "/ui/api/items"}).status_code == 401


@pytest.mark.parametrize("raw,decoded", [
    ("http:spore-nfs/tree", "spore-nfs/tree"),
    ("spore-nfs/tree", "spore-nfs/tree"),
    ("h:spore-nfs/tree", "spore-nfs/tree"),
    ("http://requests.example/spore-nfs/tree", "/spore-nfs/tree"),
    ("http:/spore-nfs/tree", "/spore-nfs/tree"),
    ("//spore-nfs/tree", "//spore-nfs/tree"),
    ("/\\spore-nfs/tree", "/spore-nfs/tree"),
    ("http:stream/0123456789abcdef", "stream/0123456789abcdef"),
    ("http:webhook", "webhook"),
    ("http:ui/api/items", "ui/api/items"),
    ("*", "*"),
    ("", "/spore-nfs/tree"),
])
def test_a_request_line_that_is_not_a_plain_path_is_not_found(client, raw, decoded):
    """A proxy sees no path in "GET http:spore-nfs/tree", so its fence does not apply; the server routes it anyway."""
    response = client.get(decoded, environ_overrides={"RAW_URI": raw, "PATH_INFO": decoded})
    assert response.status_code == 404 and b"served" not in response.data


def test_the_request_line_rule_holds_with_login_switched_off(client, monkeypatch):
    monkeypatch.setattr(auth, "is_enabled", lambda: False)
    assert client.get("/spore-nfs/tree", environ_overrides={"RAW_URI": "http:spore-nfs/tree"}).status_code == 404
    assert client.get("/spore-nfs/tree", environ_overrides={"RAW_URI": "/spore-nfs/tree"}).status_code == 200


class _NoRequestLine:
    """A server that records no request line at all: strip what werkzeug's client adds."""

    def __init__(self, wsgi_app, keep=()):
        self.wsgi_app, self.keep = wsgi_app, keep

    def __call__(self, environ, start_response):
        for key in ("RAW_URI", "REQUEST_URI"):
            if key not in self.keep:
                environ.pop(key, None)
        return self.wsgi_app(environ, start_response)


@pytest.mark.parametrize("path", ["/spore-nfs/tree", "/stream/0123456789abcdef", "/webhook", "/ui/x"])
def test_a_server_that_records_no_request_line_is_refused(client, path):
    client.application.wsgi_app = _NoRequestLine(client.application.wsgi_app)
    response = client.get(path)
    assert response.status_code == 404 and b"served" not in response.data


def test_request_uri_stands_in_when_raw_uri_is_absent(client):
    client.application.wsgi_app = _NoRequestLine(client.application.wsgi_app, keep=("REQUEST_URI",))
    assert client.get("/spore-nfs/tree", environ_overrides={"REQUEST_URI": "/spore-nfs/tree"}).status_code == 200
    assert client.get("/spore-nfs/tree", environ_overrides={"REQUEST_URI": "http:spore-nfs/tree"}).status_code == 404
    assert client.get("/spore-nfs/tree", environ_overrides={"REQUEST_URI": b"/spore-nfs/tree"}).status_code == 404


@pytest.mark.parametrize("header", ["X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port",
                                    "X-Forwarded-Server", "X-Real-Ip", "Forwarded", "Via"])
@pytest.mark.parametrize("path", ["/spore-nfs/tree", "/spore-nfs/size/0123456789abcdef", "/spore-nfs/", "/spore-nfs"])
def test_the_spore_listing_is_not_served_through_a_proxy(client, path, header):
    """Whatever path the proxy matched, and whatever Host it carried: a forwarded request gets no listing."""
    response = client.get(path, headers={header: "203.0.113.7", "Host": "requests.onyx-platform.com"},
                          environ_overrides={"RAW_URI": path})
    assert response.status_code == 404 and b"served" not in response.data


def test_an_empty_proxy_header_still_counts(client):
    assert client.get("/spore-nfs/tree", headers={"X-Forwarded-For": ""}).status_code == 404


@pytest.mark.parametrize("host", ["127.0.0.1:8088", "172.20.5.20:8088", "requests.onyx-platform.com"])
def test_the_spore_listing_is_served_to_a_direct_caller(client, host):
    response = client.get("/spore-nfs/tree", headers={"Host": host}, environ_overrides={"RAW_URI": "/spore-nfs/tree"})
    assert response.status_code == 200


def test_the_proxy_rule_holds_with_login_switched_off(client, monkeypatch):
    monkeypatch.setattr(auth, "is_enabled", lambda: False)
    assert client.get("/spore-nfs/tree", headers={"X-Forwarded-For": "203.0.113.7"}).status_code == 404


@pytest.mark.parametrize("path", ["/stream/0123456789abcdef", "/spore-stream/0123456789abcdef", "/webhook", "/health"])
def test_other_public_paths_are_still_served_through_the_proxy(client, path):
    """Players and webhooks arrive through the proxy by design; only the listing is internal."""
    response = client.get(path, headers={"X-Forwarded-For": "203.0.113.7"}, environ_overrides={"RAW_URI": path})
    assert response.status_code == 200
