"""Keep-ready: the list, the limits, and that nothing of a person is touched.

Real database, catbox, enrichment and torbox module; Plex and TorBox are small
fakes at the HTTP boundary, so no test can reach either."""
import importlib
import logging
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET

import pytest

DAY = 86400
SECRET_TITLE = "Synthetic Secret Title"


class _Resp:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code, self._payload, self.content = status, payload, content
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}", response=self)


class World:
    """A made-up library, Plex server and TorBox account."""

    def __init__(self, modules, monkeypatch):
        self.db, self.kr, self.catbox, self.torbox, self.enrichment = modules
        self.monkeypatch = monkeypatch
        self.items = {}          # rating key -> token
        self.history = []        # newest first
        self.deck = []
        self.account = {1: "f" * 40}   # torrent id -> hash; one of a person
        self.sizes = {}
        self.cached = set()
        self.adds = []           # hashes sent to createtorrent
        self.deletes = []
        self.add_answer = None   # override: callable(hash) -> _Resp
        self.plex_status = {}    # path prefix -> status
        self.playing = False
        self.next_id = 100
        self.pages = None        # override: callable(offset, page) -> _Resp
        self.lookups = []        # single torrents asked for by id

    # library ---------------------------------------------------------------
    def item(self, name, hash_no=None, show=None, season=None, episode=None, cached=True, **extra):
        info_hash = f"{hash_no if hash_no is not None else len(self.items) + 1000:040x}"
        kind = "series" if show else "movies"
        folder = show or name
        fields = {
            "token": f"tok-{name}", "info_hash": info_hash,
            "magnet": f"magnet:?xt=urn:btih:{info_hash}&dn={SECRET_TITLE}",
            "title": SECRET_TITLE, "media_type": "series" if show else "movie",
            "strm_path": f"/data/media/{kind}/{folder}/{name}.strm",
            "imdb_id": f"tt-{folder}", "season": season, "episode": episode,
            "created_at": "2020-01-01 00:00:00", **extra,
        }
        with self.db._connect() as conn:
            conn.execute(
                f"INSERT INTO virtual_items ({','.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                tuple(fields.values()))
        self.items[str(len(self.items) + 1)] = fields["strm_path"].replace(".strm", ".mkv")
        if cached:
            self.cached.add(info_hash)
        return fields["token"]

    def key(self, token):
        name = token[4:]
        return next(k for k, p in self.items.items() if p.endswith(f"/{name}.mkv"))

    def opened(self, token, days_ago=1.0, offset=1000):
        key = self.key(token)
        self.db.record_plex_playback_event(f"e{key}-{days_ago}", "s", key, "p", token, offset)
        with self.db._connect() as conn:
            conn.execute("UPDATE plex_playback_events SET last_seen_at=datetime('now', ?)"
                         " WHERE event_id=?", (f"-{int(days_ago * DAY)} seconds", f"e{key}-{days_ago}"))

    def finished(self, token, days_ago=1.0, person="1", show=None):
        item = self.db.get_virtual_item(token)
        self.history.append({
            "ratingKey": self.key(token), "accountID": person,
            "type": "episode" if item["media_type"] == "series" else "movie",
            "grandparentKey": show or item["imdb_id"], "title": SECRET_TITLE,
            "viewedAt": str(int(time.time() - days_ago * DAY))})
        self.history.sort(key=lambda row: -int(row["viewedAt"]))

    def on_deck(self, token, days_ago=1.0, offset=1000):
        self.deck.append((self.items[self.key(token)], offset, int(time.time() - days_ago * DAY)))

    # Plex ------------------------------------------------------------------
    def plex(self, method, path, params=None, **_kwargs):
        assert method == "GET"
        for prefix, status in self.plex_status.items():
            if path.startswith(prefix):
                # An error page can still look like an empty answer.
                return _Resp(status, content=b"<MediaContainer/>")
        root = ET.Element("MediaContainer")
        if path.startswith("/status/sessions/history/all"):
            assert params["sort"] == "viewedAt:desc"
            start = params["X-Plex-Container-Start"]
            for row in self.history[start:start + params["X-Plex-Container-Size"]]:
                ET.SubElement(root, "Video", row)
        elif path == "/library/onDeck":
            for file, offset, seen in self.deck:
                video = ET.SubElement(root, "Video", viewOffset=str(offset), lastViewedAt=str(seen))
                ET.SubElement(ET.SubElement(video, "Media"), "Part", file=file)
        elif path.startswith("/library/metadata/"):
            file = self.items.get(path.rsplit("/", 1)[1])
            if file is None:
                return _Resp(404)
            ET.SubElement(ET.SubElement(ET.SubElement(root, "Video"), "Media"), "Part", file=file)
        else:
            raise AssertionError(f"unexpected Plex path {path}")
        return _Resp(content=ET.tostring(root))

    # TorBox ----------------------------------------------------------------
    @staticmethod
    def no_item():
        return _Resp(404, {"success": True, "error": "ITEM_NOT_FOUND", "data": None})

    def get(self, url, params=None, **_kwargs):
        if url.endswith("/torrents/mylist"):
            data = [{"id": i, "hash": h, "download_state": "cached", "download_finished": True,
                     "size": self.sizes.get(i, 1)} for i, h in self.account.items()]
            assert params["bypass_cache"] == "true"
            if "id" in params:
                self.lookups.append(params["id"])
                found = next((t for t in data if t["id"] == params["id"]), None)
                return _Resp(payload={"success": True, "data": found}) if found else self.no_item()
            page = data[params["offset"]:params["offset"] + params["limit"]]
            if self.pages:
                return self.pages(params["offset"], page)
            return _Resp(payload={"success": True, "data": page})
        if url.endswith("/torrents/checkcached"):
            return _Resp(payload={"success": True, "data": {
                h: {} for h in params["hash"].split(",") if h in self.cached}})
        raise AssertionError(f"unexpected TorBox GET {url}")

    def post(self, url, data=None, json=None, **_kwargs):
        if url.endswith("/torrents/createtorrent"):
            info_hash = re.fullmatch(r"magnet:\?xt=urn:btih:([0-9a-f]{40})", data["magnet"]).group(1)
            assert data["add_only_if_cached"] == "true"
            self.adds.append(info_hash)
            if self.add_answer:
                return self.add_answer(info_hash)
            if info_hash in self.account.values():
                return _Resp(payload={"success": False, "error": "DUPLICATE_ITEM", "detail": "x"})
            if info_hash not in self.cached:
                return _Resp(payload={"success": False, "error": "DOWNLOAD_NOT_CACHED"})
            self.next_id += 1
            self.account[self.next_id] = info_hash
            return _Resp(payload={"success": True, "detail": "Found Cached Torrent",
                                  "data": {"torrent_id": self.next_id, "hash": info_hash}})
        if url.endswith("/torrents/controltorrent"):
            self.deletes.append(json["torrent_id"])
            self.account.pop(json["torrent_id"], None)
            return _Resp(payload={"success": True})
        raise AssertionError(f"unexpected TorBox POST {url}")

    # helpers ---------------------------------------------------------------
    def torbox_id(self, token):
        return self.db.get_virtual_item(token)["torbox_id"]

    def listed(self):
        with self.db._connect() as conn:
            return {r["token"]: r["reason"] for r in
                    conn.execute("SELECT * FROM keep_ready")}

    def later(self, hours):
        """Let time pass for the calls made so far."""
        self.torbox._CREATETORRENT_LOG.clear()
        with self.db._connect() as conn:
            conn.execute("UPDATE keep_ready_calls SET called_at=datetime(called_at, ?)",
                         (f"-{hours} hours",))


@pytest.fixture
def world(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "requests.db"))
    monkeypatch.setattr(config, "KEEP_READY_ENABLED", True)
    names = ("db", "settings", "torbox", "blacklist", "catbox", "playback_guard",
             "strm_generator", "enrichment", "keep_ready")
    for name in names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    loaded = {}
    for name in names:
        if name == "strm_generator":
            # Heavy and not used here.
            from unittest.mock import MagicMock
            loaded[name] = MagicMock()
        else:
            loaded[name] = importlib.import_module(name)
        monkeypatch.setitem(sys.modules, name, loaded[name])
    loaded["db"].init()
    w = World([loaded[n] for n in ("db", "keep_ready", "catbox", "torbox", "enrichment")], monkeypatch)
    monkeypatch.setattr(loaded["enrichment"], "_plex_request", w.plex)
    monkeypatch.setattr(loaded["torbox"].requests, "get", w.get)
    monkeypatch.setattr(loaded["torbox"].requests, "post", w.post)
    monkeypatch.setattr(loaded["playback_guard"], "active", lambda force=False: w.playing)
    return w


# ── off by default ───────────────────────────────────────────────────────────

def test_default_is_off(monkeypatch):
    monkeypatch.delenv("KEEP_READY_ENABLED", raising=False)
    import config
    source = open(config.__file__).read()
    assert 'KEEP_READY_ENABLED = _env("KEEP_READY_ENABLED", "false")' in source


def test_off_asks_nobody_and_adds_nothing(world, monkeypatch):
    token = world.item("a")
    world.opened(token)
    monkeypatch.setattr(sys.modules["config"], "KEEP_READY_ENABLED", False)
    monkeypatch.setattr(world.enrichment, "_plex_request",
                        lambda *a, **k: pytest.fail("Plex was asked"))
    monkeypatch.setattr(world.torbox.requests, "get", lambda *a, **k: pytest.fail("TorBox was asked"))
    assert world.kr.run_once() == {"status": "off"}
    assert world.adds == [] and world.listed() == {}


def test_the_setting_in_the_ui_turns_it_off(world):
    world.opened(world.item("a"))
    sys.modules["settings"].set("KEEP_READY_ENABLED", False)
    assert world.kr.run_once() == {"status": "off"}


# ── the list ─────────────────────────────────────────────────────────────────

def test_started_title_and_next_episode_are_added(world):
    movie = world.item("movie")
    seen = world.item("s1e1", show="show", season=1, episode=1)
    following = world.item("s1e2", show="show", season=1, episode=2)
    world.item("s1e3", show="show", season=1, episode=3)
    world.item("never-touched")
    world.opened(movie)
    world.finished(seen)
    result = world.kr.run_once()
    assert world.listed() == {movie: "started", following: "next"}
    assert result["added"] == 2 and result["held"] == 2
    assert world.torbox_id(movie) and world.torbox_id(following)
    assert world.torbox_id(seen) is None


def test_next_episode_can_be_the_next_season(world):
    last = world.item("s1e9", show="show", season=1, episode=9)
    first = world.item("s2e1", show="show", season=2, episode=1)
    world.finished(last)
    world.kr.run_once()
    assert world.listed() == {first: "next"}


def test_every_person_counts_with_their_newest_episode(world):
    eps = [world.item(f"e{n}", show="show", season=1, episode=n) for n in range(1, 8)]
    for day, episode in enumerate((3, 2, 1), start=1):
        world.finished(eps[episode - 1], days_ago=day, person="1")
    world.finished(eps[5], days_ago=4, person="2")
    world.kr.run_once()
    assert world.listed() == {eps[3]: "next", eps[6]: "next"}


def test_finished_titles_are_not_started_titles(world):
    movie = world.item("movie")
    world.opened(movie, days_ago=2)
    world.finished(movie, days_ago=2.01)
    again = world.item("again")
    world.finished(again, days_ago=9)
    world.opened(again, days_ago=1)
    world.kr.run_once()
    assert world.listed() == {again: "started"}


def test_on_deck_counts_only_started_titles(world):
    halfway, untouched = world.item("halfway"), world.item("untouched")
    world.on_deck(halfway)
    world.on_deck(untouched, offset=0)
    world.kr.run_once()
    assert world.listed() == {halfway: "started"}


def test_old_plays_do_not_count(world):
    for n, how in enumerate((world.opened, world.on_deck, world.finished)):
        token = world.item(f"e{n}1", show=f"show{n}", season=1, episode=1)
        world.item(f"e{n}2", show=f"show{n}", season=1, episode=2)
        how(token, days_ago=world.kr.WINDOW_DAYS + 1)
    result = world.kr.run_once()
    assert result["listed"] == 0 and world.adds == []


def test_newest_started_titles_come_first_and_the_list_is_capped(world, monkeypatch):
    monkeypatch.setattr(world.kr, "MAX_TITLES", 3)
    tokens = [world.item(f"m{n}") for n in range(5)]
    for n, token in enumerate(tokens):
        world.opened(token, days_ago=n + 1)
    result = world.kr.run_once()
    assert set(world.listed()) == set(tokens[:3])
    assert result["refused"]["list_full"] == 2


def test_real_limits():
    source = open(importlib.import_module("config").__file__.replace("config.py", "keep_ready.py")).read()
    assert "\nMAX_TITLES = 200\n" in source and "\nMAX_CALLS_PER_HOUR = 10\n" in source


@pytest.mark.parametrize("path", ["/status/sessions/history/all", "/library/onDeck", "/library/metadata/"])
def test_a_source_that_fails_changes_nothing(world, path):
    first = world.item("first")
    seen = world.item("s1e1", show="show", season=1, episode=1)
    world.item("s1e2", show="show", season=1, episode=2)
    world.opened(first)
    world.kr.run_once()
    before, adds = world.listed(), list(world.adds)
    world.finished(seen)
    world.opened(world.item("second"))
    world.plex_status[path] = 500
    assert world.kr.run_once() == {"status": "no_list"}
    assert world.listed() == before and world.adds == adds


def test_an_error_text_does_not_reach_the_log(world, caplog):
    world.opened(world.item("m"))

    def broken(*_args, **_kwargs):
        raise OSError(f"/library/{SECRET_TITLE} at http://plex.invalid")

    world.monkeypatch.setattr(world.enrichment, "_plex_request", broken)
    assert world.kr.run_once() == {"status": "no_list"}
    world.monkeypatch.setattr(world.enrichment, "_plex_request", world.plex)
    world.monkeypatch.setattr(world.torbox, "iter_torrents", broken)
    assert world.kr.run_once()["status"] == "no_account"
    assert "OSError" in caplog.text
    assert SECRET_TITLE not in caplog.text and "plex.invalid" not in caplog.text


def test_a_view_of_a_deleted_plex_item_is_skipped(world):
    token = world.item("s1e1", show="show", season=1, episode=1)
    world.finished(token)
    world.history[0]["ratingKey"] = "999"
    result = world.kr.run_once()
    assert result["status"] == "ok" and result["refused"] == {"unknown": 1}


# ── limits ───────────────────────────────────────────────────────────────────

def test_ten_an_hour_and_the_rest_later(world):
    for n in range(23):
        world.opened(world.item(f"m{n}"), days_ago=n + 1)
    per_run = []
    # The per-minute guard of torbox.py is not what is measured here.
    world.monkeypatch.setattr(world.torbox, "_BACKGROUND_LIMIT_MIN", 99)
    for _ in range(4):
        per_run.append(world.kr.run_once()["added"])
    assert per_run == [5, 5, 0, 0]
    world.later(1)
    assert [world.kr.run_once()["added"] for _ in range(3)] == [5, 5, 0]
    world.later(1)
    assert world.kr.run_once()["added"] == 3
    assert len(world.adds) == len(set(world.adds)) == 23


def test_the_hourly_limit_survives_a_restart(world):
    world.monkeypatch.setattr(world.torbox, "_BACKGROUND_LIMIT_MIN", 99)
    for n in range(12):
        world.opened(world.item(f"m{n}"), days_ago=n + 1)
    world.kr.run_once(), world.kr.run_once()
    world.torbox._CREATETORRENT_LOG.clear()
    assert world.kr.run_once()["stopped"] == "own_limit"
    assert len(world.adds) == 10


def test_playback_keeps_its_share_of_the_hourly_budget(world):
    now = time.time()
    world.torbox._CREATETORRENT_LOADED = True
    world.torbox._CREATETORRENT_LOG.extend((now - 600, "catbox-readd") for _ in range(40))
    world.opened(world.item("m"))
    result = world.kr.run_once()
    assert result["stopped"] == "rate_limited" and world.adds == []
    world.torbox._CREATETORRENT_LOG.clear()
    assert world.kr.run_once()["added"] == 1  # not held against the title


def test_never_more_than_the_limit_in_the_account(world, monkeypatch):
    monkeypatch.setattr(world.kr, "MAX_TITLES", 2)
    old = [world.item(f"old{n}") for n in range(2)]
    for token in old:
        world.opened(token, days_ago=2)
    assert world.kr.run_once()["added"] == 2
    new = world.item("new")
    world.opened(new, days_ago=0.5)
    # The list moved on, the account still holds both older ones.
    result = world.kr.run_once()
    assert new in world.listed() and result["added"] == 0 and result["stopped"] == "own_limit"
    assert world.catbox.release_idle() == 1
    assert world.kr.run_once()["added"] == 1


def test_a_torrent_left_behind_by_a_release_swap_still_counts(world, monkeypatch):
    monkeypatch.setattr(world.kr, "MAX_TITLES", 1)
    token = world.item("m")
    world.opened(token)
    world.kr.run_once()
    with world.db._connect() as conn:
        conn.execute("UPDATE virtual_items SET info_hash=?, torbox_id=NULL WHERE token=?",
                     ("e" * 40, token))
    world.cached.add("e" * 40)
    world.later(25)
    result = world.kr.run_once()
    assert result["held"] == 1 and result["stopped"] == "own_limit"
    assert len(world.adds) == 1


@pytest.mark.parametrize("name,value", [("QUOTA_WARN_TORRENT_COUNT", 3), ("QUOTA_WARN_SIZE_GB", 10)])
def test_stops_at_the_limits_of_the_account(world, monkeypatch, name, value):
    monkeypatch.setattr(sys.modules["config"], name, value)
    world.account.update({2: "2" * 40, 3: "3" * 40})
    world.sizes = {1: 11 * 1024 ** 3}
    world.opened(world.item("m"))
    result = world.kr.run_once()
    assert result["stopped"] == "account_limit" and world.adds == []


@pytest.mark.parametrize("code,status", [
    ("ACTIVE_LIMIT", 200), ("MONTHLY_LIMIT", 403), ("COOLDOWN_LIMIT", 400), ("", 200), ("", 500)])
def test_a_refusal_by_torbox_ends_the_run_and_two_pause_it(world, code, status):
    for n in range(4):
        world.opened(world.item(f"m{n}"), days_ago=n + 1)
    world.add_answer = lambda _hash: _Resp(status, {"success": False, "error": code})
    result = world.kr.run_once()
    assert len(world.adds) == 1 and result["added"] == 0 and result["stopped"]
    world.kr.run_once()
    assert len(world.adds) == 2 and world.adds[0] != world.adds[1]
    world.add_answer = None
    assert world.kr.run_once()["stopped"] == "paused_after_errors"
    assert len(world.adds) == 2
    world.later(25)
    assert world.kr.run_once()["added"] == 4


def test_429_ends_the_run(world):
    for n in range(3):
        world.opened(world.item(f"m{n}"), days_ago=n + 1)
    world.add_answer = lambda _hash: _Resp(429, headers={"Retry-After": "60"})
    assert world.kr.run_once()["stopped"] == "rate_limited"
    assert len(world.adds) == 1


def test_a_lost_answer_is_not_tried_again_the_same_day(world):
    world.opened(world.item("m"))

    def lost(_hash):
        raise OSError("connection lost")

    world.add_answer = lost
    assert world.kr.run_once()["stopped"] == "failed_oserror"
    world.add_answer = None
    assert world.kr.run_once()["refused"] == {"tried_today": 1}
    assert len(world.adds) == 1


# ── what belongs to a person ─────────────────────────────────────────────────

def test_what_is_in_the_account_already_is_not_added_or_claimed(world):
    token = world.item("m", hash_no=int("f" * 40, 16))
    world.opened(token)
    result = world.kr.run_once()
    assert result["ready"] == 1 and result["added"] == 0 and world.adds == []
    assert world.torbox_id(token) is None
    world.monkeypatch.setattr(sys.modules["config"], "KEEP_READY_ENABLED", False)
    world.catbox.release_idle()
    assert world.deletes == [] and 1 in world.account


@pytest.mark.parametrize("status", [200, 400, 409])
def test_added_by_a_person_since_the_listing_is_not_claimed(world, status):
    token = world.item("m")
    world.opened(token)

    def duplicate(info_hash):
        world.account[7] = info_hash
        return _Resp(status, {"success": False, "error": "DUPLICATE_ITEM", "data": {"torrent_id": 7}})

    world.add_answer = duplicate
    result = world.kr.run_once()
    assert result["added"] == 0 and result["refused"] == {"already_present": 1}
    assert result["stopped"] == ""
    assert world.torbox_id(token) is None
    world.monkeypatch.setattr(sys.modules["config"], "KEEP_READY_ENABLED", False)
    world.catbox.release_idle()
    assert world.deletes == [] and 7 in world.account


def test_a_success_for_a_torrent_that_was_there_before_is_not_claimed(world):
    token = world.item("m")
    world.opened(token)
    world.add_answer = lambda _hash: _Resp(payload={"success": True, "data": {"torrent_id": 1}})
    result = world.kr.run_once()
    assert result["added"] == 0 and result["held"] == 0
    assert result["refused"] == {"already_present": 1} and world.torbox_id(token) is None


def test_an_empty_account_is_not_believed(world):
    world.account.clear()
    world.opened(world.item("m"))
    assert world.kr.run_once()["status"] == "no_account"
    assert world.adds == []


def _big_account(world, size=2500):
    world.next_id = 5000
    world.account = {n: f"{n + 10 ** 6:040x}" for n in range(1, size + 1)}


@pytest.mark.parametrize("answer", [
    lambda offset, page: _Resp(403, {"success": False, "error": "AUTH_ERROR"}),
    lambda offset, page: _Resp(200, {"success": False, "error": "DATABASE_ERROR", "data": None}),
    lambda offset, page: _Resp(200, {"success": True, "data": None}),
    lambda offset, page: _Resp(200, {"data": []}),
    lambda offset, page: _Resp(429),
    lambda offset, page: _Resp(500),
    lambda offset, page: _Resp(404, {"success": False, "error": "ENDPOINT_NOT_FOUND"}),
    # The same page again: the list moved while it was read.
    lambda offset, page: _Resp(200, {"success": True, "data": [{"id": 1, "hash": "x"}]}),
])
def test_an_account_listing_that_ends_early_adds_nothing(world, answer):
    _big_account(world)
    held = world.item("held")
    world.opened(held, days_ago=2)
    world.kr.run_once()
    assert len(world.adds) == 1
    world.opened(world.item("m"))
    world.pages = lambda offset, page: (answer(offset, page) if offset >= 1000 else
                                        _Resp(200, {"success": True, "data": page}))
    assert world.kr.run_once()["status"] == "no_account"
    assert len(world.adds) == 1
    assert len(world.db.get_keep_ready_torrents()) == 1


def test_an_account_with_more_pages_than_allowed_adds_nothing(world, monkeypatch):
    _big_account(world)
    world.opened(world.item("m"))
    monkeypatch.setenv("SPORE_MYLIST_MAX_PAGES", "2")
    assert world.kr.run_once()["status"] == "no_account" and world.adds == []
    monkeypatch.setenv("SPORE_MYLIST_MAX_PAGES", "3")
    assert world.kr.run_once()["added"] == 1


def test_an_account_that_ends_on_a_full_page_is_complete(world):
    _big_account(world, 2000)
    world.next_id = 5000
    world.opened(world.item("m"))
    world.pages = lambda offset, page: (_Resp(200, {"success": True, "data": page}) if page
                                        else world.no_item())
    assert world.kr.run_once()["added"] == 1


def test_other_users_of_the_listing_see_no_change(world):
    world.monkeypatch.setattr(world.torbox.requests, "get", lambda url, params, **_kw: (
        _Resp(403) if params["offset"] or "bypass_cache" in params else
        _Resp(200, {"data": [{"id": n} for n in range(1000)]})))
    assert len(list(world.torbox.iter_torrents())) == 1000


@pytest.mark.parametrize("answer,gone", [
    (_Resp(404, {"success": True, "error": "ITEM_NOT_FOUND", "data": None}), True),
    (_Resp(404, {"success": False, "error": "ENDPOINT_NOT_FOUND"}), False),
    (_Resp(200, {"success": True, "data": None}), False),
    (_Resp(429, {"success": False, "error": "RATE_LIMIT_EXCEEDED"}), False),
    (_Resp(500, {"success": False, "error": "DATABASE_ERROR"}), False),
    (_Resp(200, None), False),
])
def test_only_a_clear_answer_means_gone(world, answer, gone):
    world.monkeypatch.setattr(world.torbox.requests, "get", lambda *a, **k: answer)
    assert world.torbox.torrent_is_gone(5) is gone


def test_no_answer_does_not_mean_gone(world):
    def no_route(*_args, **_kwargs):
        raise world.torbox.requests.ConnectionError

    world.monkeypatch.setattr(world.torbox.requests, "get", no_route)
    assert world.torbox.torrent_is_gone(7) is False


def test_a_torrent_missing_from_the_list_counts_until_torbox_says_it_is_gone(world, monkeypatch):
    monkeypatch.setattr(world.kr, "MAX_TITLES", 1)
    world.opened(world.item("old"), days_ago=2)
    world.kr.run_once()
    world.pages = lambda offset, page: _Resp(200, {"success": True, "data": [
        t for t in page if t["id"] == 1]})
    world.opened(world.item("new"))
    result = world.kr.run_once()
    assert result["held"] == 1 and result["added"] == 0 and world.lookups == [101]
    del world.account[101]
    assert world.kr.run_once()["added"] == 1


def test_nothing_happens_while_somebody_watches(world):
    world.opened(world.item("m"))
    world.playing = True
    assert world.kr.run_once() == {"status": "deferred"}
    assert world.adds == [] and world.listed() == {}


def test_playback_that_starts_during_a_run_stops_it(world):
    for n in range(3):
        world.opened(world.item(f"m{n}"), days_ago=n + 1)
    answers = iter([False, False, True, True])
    world.monkeypatch.setattr(world.kr.playback_guard, "active", lambda force=False: next(answers))
    result = world.kr.run_once()
    assert result["added"] == 1 and result["stopped"] == "playback"


# ── only what TorBox holds, only the title's own release ─────────────────────

def test_only_releases_torbox_holds(world):
    world.opened(world.item("m", cached=False))
    result = world.kr.run_once()
    assert world.adds == [] and result["refused"] == {"not_held_by_torbox": 1}


def test_a_release_that_just_left_torbox_does_not_pause_the_rest(world):
    gone, held = world.item("gone"), world.item("held")
    world.opened(gone, days_ago=1)
    world.opened(held, days_ago=2)
    real = world.get

    def stale(url, params=None, **kwargs):
        answer = real(url, params=params, **kwargs)
        if url.endswith("checkcached"):
            world.cached.discard(world.db.get_virtual_item(gone)["info_hash"])
        return answer

    world.monkeypatch.setattr(world.torbox.requests, "get", stale)
    result = world.kr.run_once()
    assert result["added"] == 1 and result["refused"] == {"not_held_by_torbox": 1}
    assert world.torbox_id(gone) is None and world.torbox_id(held)


def test_other_kinds_of_items_are_refused(world):
    world.opened(world.item("usenet", protocol="usenet"))
    world.opened(world.item("other", debrid_provider="realdebrid"))
    world.opened(world.item("nohash", info_hash="abc"))
    bad = world.item("bad")
    world.opened(bad)
    for _ in range(10):
        sys.modules["blacklist"].record_failure(world.db.get_virtual_item(bad)["info_hash"], "x")
    result = world.kr.run_once()
    assert world.adds == []
    assert result["refused"] == {"not_a_torbox_torrent": 2, "no_hash": 1, "blacklisted": 1}


def test_episodes_of_one_pack_are_added_once(world):
    first = world.item("s1e1", hash_no=5, show="show", season=1, episode=1)
    second = world.item("s1e2", hash_no=5, show="show", season=1, episode=2)
    world.opened(first)
    result = world.kr.run_once()
    assert result["listed"] == 2 and len(world.adds) == 1
    assert world.torbox_id(first) and world.torbox_id(second) is None


def test_a_stale_id_is_replaced(world):
    token = world.item("m", torbox_id=55)
    world.opened(token)
    assert world.kr.run_once()["added"] == 1
    assert world.torbox_id(token) in world.account


def test_a_title_that_moves_during_the_add_is_not_claimed_and_nothing_is_deleted(world):
    token = world.item("m")
    world.opened(token)

    def swapped(info_hash):
        with world.db._connect() as conn:
            conn.execute("UPDATE virtual_items SET info_hash=? WHERE token=?", ("e" * 40, token))
        world.account[8] = info_hash
        return _Resp(payload={"success": True, "data": {"torrent_id": 8}})

    world.add_answer = swapped
    result = world.kr.run_once()
    assert result["added"] == 0 and result["refused"] == {"changed": 1}
    assert result["held"] == 1  # it counts, though no title points to it
    assert world.deletes == [] and world.torbox_id(token) is None


def test_a_torrent_of_a_person_survives_a_title_that_moves_during_the_add(world):
    token = world.item("m")
    world.opened(token)

    def swapped(_hash):
        with world.db._connect() as conn:
            conn.execute("UPDATE virtual_items SET info_hash=? WHERE token=?", ("e" * 40, token))
        return _Resp(payload={"success": True, "data": {"torrent_id": 1}})

    world.add_answer = swapped
    world.kr.run_once()
    assert world.deletes == [] and 1 in world.account


def test_a_claim_made_during_the_add_wins(world):
    token = world.item("m")
    world.opened(token)

    def claimed(info_hash):
        with world.db._connect() as conn:
            conn.execute("UPDATE virtual_items SET torbox_id=1 WHERE token=?", (token,))
        world.account[8] = info_hash
        return _Resp(payload={"success": True, "data": {"torrent_id": 8}})

    world.add_answer = claimed
    assert world.kr.run_once()["added"] == 0
    assert world.torbox_id(token) == 1 and world.deletes == []


def test_an_id_is_only_stale_when_torbox_says_so(world):
    token = world.item("m", torbox_id=55)
    world.account[55] = "5" * 40
    world.opened(token)
    world.pages = lambda offset, page: _Resp(200, {"success": True, "data": page[:1]})
    assert world.kr.run_once()["refused"] == {"changed": 1}
    assert world.torbox_id(token) == 55 and world.adds == []


def test_refused_calls_use_up_the_room(world):
    world.monkeypatch.setattr(world.torbox, "_BACKGROUND_LIMIT_MIN", 99)
    for n in range(14):
        world.opened(world.item(f"m{n}"), days_ago=n + 1)
    world.add_answer = lambda _hash: _Resp(400, {"success": False, "error": "DOWNLOAD_NOT_CACHED"})
    seen = []
    for _ in range(3):
        world.kr.run_once()
        seen.append(len(world.adds))
    assert seen == [5, 10, 10]


def test_a_call_that_never_ended_counts(world):
    token = world.item("m")
    world.opened(token)

    def killed(_hash):
        raise KeyboardInterrupt

    world.add_answer = killed
    with pytest.raises(KeyboardInterrupt):
        world.kr.run_once()
    world.add_answer = None
    assert world.kr.run_once()["refused"] == {"tried_today": 1} and len(world.adds) == 1


def test_the_add_waits_for_a_player_on_the_same_title(world):
    token = world.item("m")
    world.opened(token)
    done = threading.Event()
    with world.catbox._token_lock(token):
        worker = threading.Thread(target=lambda: (world.kr.run_once(), done.set()))
        worker.start()
        assert not done.wait(0.4) and world.adds == []
        with world.db._connect() as conn:
            conn.execute("UPDATE virtual_items SET torbox_id=1 WHERE token=?", (token,))
    worker.join(10)
    assert done.is_set() and world.adds == [] and world.torbox_id(token) == 1


# ── the clean-up ─────────────────────────────────────────────────────────────

def test_listed_titles_stay_and_leave_when_it_is_off(world, monkeypatch):
    kept, idle = world.item("kept"), world.item("idle", torbox_id=1)
    world.opened(kept)
    world.kr.run_once()
    added = world.torbox_id(kept)
    assert world.catbox.release_idle() == 1
    assert world.torbox_id(kept) == added and world.torbox_id(idle) is None
    monkeypatch.setattr(sys.modules["config"], "KEEP_READY_ENABLED", False)
    assert world.catbox.release_idle() == 1
    assert world.deletes == [1, added] and world.torbox_id(kept) is None


def test_a_title_that_leaves_the_list_is_released(world):
    token = world.item("m")
    world.opened(token)
    world.kr.run_once()
    with world.db._connect() as conn:
        conn.execute("DELETE FROM plex_playback_events")
    assert world.kr.run_once()["listed"] == 0
    assert world.catbox.release_idle() == 1
    assert world.torbox_id(token) is None


def test_a_list_nobody_renews_stops_holding_titles(world):
    world.opened(world.item("m"))
    world.kr.run_once()
    with world.db._connect() as conn:
        conn.execute("UPDATE keep_ready SET listed_at=datetime('now', '-47 hours')")
    assert world.catbox.release_idle() == 0
    with world.db._connect() as conn:
        conn.execute("UPDATE keep_ready SET listed_at=datetime('now', '-49 hours')")
    assert world.catbox.release_idle() == 1


def test_an_unreadable_list_releases_nothing(world, monkeypatch):
    world.item("idle", torbox_id=1)

    def broken(_hours):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(world.db, "get_keep_ready_hashes", broken)
    assert world.catbox.release_idle() == 0 and world.deletes == []


def test_the_list_is_replaced_whole_or_not_at_all(world):
    world.db.save_keep_ready_list([("a", "1" * 40, "started")])
    with pytest.raises(Exception):
        world.db.save_keep_ready_list([("b", "2" * 40, "next"), ("c", None, "next")])
    assert world.listed() == {"a": "started"}


# ── no titles, and the counts ────────────────────────────────────────────────

def test_no_titles_in_logs_or_table(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.opened(world.item("m"))
    world.finished(world.item("s1e1", show="show", season=1, episode=1))
    world.item("s1e2", show="show", season=1, episode=2)
    world.opened(world.item("fails"), days_ago=3)
    answers = iter([None, None])

    def answer(info_hash):
        if next(answers, "stop") is None:
            world.next_id += 1
            world.account[world.next_id] = info_hash
            return _Resp(payload={"success": True, "data": {"torrent_id": world.next_id}})
        return _Resp(payload={"success": False, "error": "X", "detail": SECRET_TITLE})

    world.add_answer = answer
    result = world.kr.run_once()
    assert result["added"] == 2 and result["stopped"] == "refused_x"
    text = caplog.text
    assert "Keep ready: listed=3" in text and SECRET_TITLE not in text
    with world.db._connect() as conn:
        rows = [tuple(r) for r in conn.execute("SELECT * FROM keep_ready")]
    assert rows and SECRET_TITLE not in repr(rows)


def test_counts_are_published(world):
    from prometheus_client import REGISTRY
    before = REGISTRY.get_sample_value("mycelium_keep_ready_added_total") or 0
    world.opened(world.item("m"))
    world.opened(world.item("n", cached=False), days_ago=2)
    world.kr.run_once()

    def value(name, **labels):
        return REGISTRY.get_sample_value(name, labels or None)

    assert value("mycelium_keep_ready_added_total") == before + 1
    assert value("mycelium_keep_ready_titles", state="listed") == 2
    assert value("mycelium_keep_ready_titles", state="held") == 1
    assert value("mycelium_keep_ready_refused", reason="not_held_by_torbox") == 1
    world.monkeypatch.setattr(sys.modules["config"], "KEEP_READY_ENABLED", False)
    world.kr.run_once()
    assert value("mycelium_keep_ready_titles", state="held") == 0
    assert value("mycelium_keep_ready_refused", reason="not_held_by_torbox") is None


# ── torbox.add_magnet keeps its behaviour for everybody else ─────────────────

def test_other_callers_still_see_a_duplicate_as_success(world):
    answers = []

    def post(url, data=None, **_kwargs):
        answers.append(data)
        return _Resp(payload={"success": False, "error": "DUPLICATE_ITEM", "data": {"id": 9}})

    world.monkeypatch.setattr(world.torbox.requests, "post", post)
    assert world.torbox.add_magnet("magnet:?x", reason="catbox-readd") == {"id": 9}
    assert answers == [{"magnet": "magnet:?x"}]
