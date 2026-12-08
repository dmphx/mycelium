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
