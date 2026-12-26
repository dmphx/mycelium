"""Every Jellyfin caller signs in with the header that Jellyfin 10.x and 12 both read."""
import importlib.util
import pathlib
import sys
from types import SimpleNamespace

import pytest

import app
import continue_watching
import health
import media_servers

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("real_jellyfin", ROOT / "jellyfin.py")  # conftest puts a mock in its place
jellyfin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(jellyfin)

KEY = "0123456789abcdef-made-up"
USER = "11111111111141118111111111111111"
WANT = f'MediaBrowser Token="{KEY}"'
VALUES = {"JELLYFIN_URL": "http://jellyfin.invalid", "JELLYFIN_API_KEY": KEY}


@pytest.fixture
def sent(monkeypatch):
    """Record every request and answer it like a Jellyfin with one film."""
    calls = []

    def answer(method):
        def request(url, headers=None, **kwargs):
            calls.append((method, url, dict(headers or {})))
            if url.endswith("/Users"):
                data = [{"Id": USER, "Policy": {"IsDisabled": False}}]
            else:
                data = [] if url.endswith("/ScheduledTasks") else {"Items": [{"Id": "1", "Name": "Film", "Type": "Movie"}] * 2}
            return SimpleNamespace(status_code=200, ok=True, text="", json=lambda: data, raise_for_status=lambda: None,
                                   headers={"content-type": "application/json"}, elapsed=None)
        return request
    import requests
    monkeypatch.setattr(requests, "get", answer("GET"))
    monkeypatch.setattr(requests, "post", answer("POST"))
    settings = SimpleNamespace(get=lambda name, default=None: VALUES.get(name, default))
    monkeypatch.setitem(sys.modules, "settings", settings)
    monkeypatch.setattr(jellyfin, "settings", settings)
    monkeypatch.setattr(health, "settings", settings)
    monkeypatch.setattr(continue_watching, "_settings", settings)
    for module in (app, health, media_servers, continue_watching):
        monkeypatch.setattr(module, "jellyfin", jellyfin)
    monkeypatch.setattr(media_servers, "_cfg", lambda name, default="": VALUES.get(name, default))
    return calls


def _check(calls, *paths):
    ours = [c for c in calls if c[1].startswith("http://jellyfin.invalid")]
    for path in paths:
        assert any(path in url for _, url, _ in ours), path
    for _, url, headers in ours:
        names = {name.lower() for name in headers}
        assert headers.get("Authorization") == WANT, url
        assert not names & {"x-emby-token", "x-mediabrowser-token", "x-emby-authorization"}, url
        assert KEY not in url


@pytest.mark.parametrize("call, paths", [
    (lambda: jellyfin._do_refresh(), ["/Library/Refresh"]),
    (lambda: jellyfin.is_scanning(), ["/ScheduledTasks"]),
    (lambda: jellyfin.merge_duplicate_versions(), ["/Items", "/Videos/MergeVersions"]),
    (lambda: jellyfin.refresh_missing_images(), ["/Items"]),
    (lambda: media_servers._scan_jellyfin([{"Path": "/x", "UpdateType": "Created"}]), ["/Library/Media/Updated"]),
    (lambda: continue_watching._jellyfin_resume_items(), ["/Users", f"/Users/{USER}/Items/Resume"]),
])
def test_caller_sends_the_current_header(sent, call, paths):
    call()
    _check(sent, *paths)


def test_health_check_sends_the_current_header(sent, monkeypatch):
    monkeypatch.setattr(health, "_ping", lambda name, url, headers=None, **_: sent.append(("GET", url, headers or {})) or {})
    health.check_all()
    _check(sent, "/System/Info/Public")


@pytest.mark.parametrize("view, request_args, path", [
    ("ui_api_jellyfin_item", {"path": "/?imdb_id=tt0000001"}, "/Items"),
    ("ui_api_jellyfin_items", {"path": "/?imdb_ids=tt0000001"}, "/Items"),
    ("setup_test", {"path": "/", "method": "POST", "data": VALUES}, "/System/Info/Public"),
])
def test_a_page_sends_the_current_header(sent, monkeypatch, view, request_args, path):
    monkeypatch.setattr(app, "_jellyfin_item_cache", {})
    function = getattr(app, view)
    while hasattr(function, "__wrapped__"):
        function = function.__wrapped__
    with app.app.test_request_context(**request_args):
        function(*(["jellyfin"] if view == "setup_test" else []))
    _check(sent, path)


def test_without_a_key_no_header_is_sent():
    assert jellyfin.auth_header("") == {} == jellyfin.auth_header(None)


def test_no_source_file_uses_an_old_sign_in():
    old = ("x-emby-token", "x-mediabrowser-token", "x-emby-authorization")
    for path in [*ROOT.glob("*.py"), *ROOT.glob("plugins/**/*.py")]:
        code = "\n".join(line for line in path.read_text().splitlines() if "no longer reads" not in line).lower()
        assert not [name for name in old if name in code], path.name
