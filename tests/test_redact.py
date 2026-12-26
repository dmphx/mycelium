"""Credentials in the path of a URL are masked like those in its query string."""
import logging
import time
from types import SimpleNamespace

import pytest
import requests

import notify
import redact

BOT = "123456789:" + "Abc_def-" * 4
HOOK = "Zyx-wvu_" * 8
ADDON = "torbox=" + "a1b2c3d4" * 4 + "|sort=seeders"


@pytest.mark.parametrize("text,secret,left", [
    (f"https://api.telegram.org/bot{BOT}/sendMessage", BOT, "https://api.telegram.org/bot***/sendMessage"),
    (f"url: /bot{BOT.replace(':', '%3A')}/sendMessage (Caused by X)", BOT[10:], "url: /bot***/sendMessage (Caused by X)"),
    (f"https://discord.com/api/webhooks/123456/{HOOK}", HOOK, "https://discord.com/api/webhooks/***"),
    (f"url: /api/v10/webhooks/123456/{HOOK}?wait=1", HOOK, "url: /api/v10/webhooks/***?wait=1"),
    (f"https://addon.example/{ADDON}/stream/movie/tt0000001.json", ADDON, "https://addon.example/***/stream/movie/tt0000001.json"),
    (f"url: /stremio/id/{ADDON}/stream/series/tt0000001:1:2.json", ADDON, "url: /***/stream/series/tt0000001:1:2.json"),
    (f"'https://addon.example:8443/{ADDON}/manifest.json'", ADDON, "'https://addon.example:8443/***/manifest.json'"),
    (f"https://a.example/{ADDON}/manifest.json,https://b.example/x,{ADDON}/manifest.json", ADDON,
     "https://a.example/***/manifest.json,https://b.example/***/manifest.json"),
    (f"https://a.example/{ADDON}/stream/movie/tt1.json,https://b.example/{ADDON}/stream/movie/tt1.json", ADDON,
     "https://a.example/***/stream/movie/tt1.json,https://b.example/***/stream/movie/tt1.json"),
    (f"https://a.example/{ADDON},https://b.example/x/manifest.json", ADDON, "https://a.example/***/manifest.json"),
])
def test_path_credentials_are_masked(text, secret, left):
    assert redact.redact(text) == left and secret not in left
    assert redact.redact(left) == left


@pytest.mark.parametrize("text", [
    "https://addon.example/stream/movie/tt0000001.json",
    "https://addon.example/manifest.json",
    "https://a.example/manifest.json,https://b.example/manifest.json",
    "url: /stream/series/tt0000001:1:2.json",
    "GET /api/webhooks HTTP/1.1",
    "/library/bots/robot12/file.mkv",
    "/data/media/movies/A Film (2020)/A Film.strm",
    "https://addon.example/a then /b",
])
def test_plain_paths_stay_as_they_are(text):
    assert redact.redact(text) == text


def test_the_masks_from_before_still_hold():
    assert redact.redact("/x?token=abc&b=1 Bearer abcdefghij") == "/x?token=***&b=1 Bearer ***"


@pytest.mark.parametrize("text,left", [
    ('MediaBrowser Token="made up"', 'MediaBrowser Token="***"'),
    ('Authorization: MediaBrowser Token="made up", Client="x"', 'Authorization: *** Token="***", Client="x"'),
    ("{'Authorization': 'MediaBrowser Token=\"made up\"'}", "{'Authorization': 'MediaBrowser Token=\"***\"'}"),
    (r'{"Authorization": "MediaBrowser Token=\"made up\""}', '{"Authorization": "MediaBrowser Token="***""}'),
    ('MediaBrowser Token="made up', 'MediaBrowser Token="***"'),
])
def test_the_quoted_token_of_jellyfin_is_masked(text, left):
    assert redact.redact(text) == left
    assert redact.redact(left) == left


@pytest.mark.parametrize("key", ["made-up-key\n", "made-up\nkey", " made-up-key\r\n"])
def test_a_refused_jellyfin_header_does_not_show_its_key(key):
    # requests quotes the whole value of a header it refuses.
    with pytest.raises(requests.exceptions.InvalidHeader) as refused:
        requests.Request("GET", "http://jellyfin.example/", headers={"Authorization": f'MediaBrowser Token="{key}"'}).prepare()
    assert "made-up" in str(refused.value)
    clean = redact.safe_exc(refused.value)
    assert "made" not in clean and "key" not in clean and "***" in clean


def test_long_text_is_quick():
    started = time.monotonic()
    for text in ("/a" * 100_000, "://" * 60_000, " /" + "a" * 200_000, "/webhooks/" * 20_000, "/a/manifest.json" * 20_000,
                 'token="' * 40_000, "token=" * 40_000):
        redact.redact(text)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("name", ["discord", "telegram"])
def test_a_failed_notice_hides_its_address(monkeypatch, caplog, name):
    values = {"DISCORD_WEBHOOK_URL": f"https://discord.com/api/webhooks/123456/{HOOK}"} if name == "discord" else {
        "TELEGRAM_BOT_TOKEN": BOT, "TELEGRAM_CHAT_ID": "1"}
    monkeypatch.setattr(notify, "settings", SimpleNamespace(get=lambda key, default=None: values.get(key, default)))

    def fail(url, **_kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url.split('/', 3)[3].join(['/', ''])}")

    monkeypatch.setattr(notify.requests, "post", fail)
    with caplog.at_level(logging.WARNING):
        notify.send("title", "text")
    result = notify.test()[name]
    for seen in (caplog.text, result):
        assert "Max retries exceeded" in seen and "***" in seen
        assert BOT not in seen and HOOK[:12] not in seen
