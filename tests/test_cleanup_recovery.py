"""Synthetic files and a throwaway SQLite database for repeated cleanup."""
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import cleanup

DB_SOURCE = Path(__file__).resolve().parents[1] / "db.py"
spec = importlib.util.spec_from_file_location("synthetic_real_db", DB_SOURCE)
db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db)


def test_cleanup_keeps_account_backed_file_on_second_run(monkeypatch, tmp_path):
    media = tmp_path / "media"
    folder = media / "movies" / "Synthetic (2021)"
    folder.mkdir(parents=True)
    old = folder / "Synthetic (2021) long old 1080p release.strm"
    new = folder / "Synthetic (2021).strm"
    old.write_text("torrent_id=5")
    conn = sqlite3.connect(tmp_path / "synthetic.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db._DDL)
    @contextmanager
    def connect():
        yield conn
    monkeypatch.setattr(db, "_connect", connect)
    monkeypatch.setattr(cleanup, "db", db)
    monkeypatch.setattr(cleanup, "MEDIA_PATH", str(media))
    for name in ("rename_messy_series_folders", "rename_messy_movie_folders", "merge_movie_duplicates", "merge_series_duplicates", "remove_orphan_folders"):
        monkeypatch.setattr(cleanup, name, lambda: 0)
    monkeypatch.setattr(cleanup, "_regenerate_wrong_files", lambda *_args: 0)
    monkeypatch.setattr(cleanup, "_resolve_imdb", lambda *_args: "tt1234567")
    monkeypatch.setattr(cleanup, "_fetch_candidates", lambda *_args: [SimpleNamespace(info_hash="invented", magnet="invented")])
    account, additions = [], []
    def add(*_args, **_kwargs):
        additions.append(1)
        if not account:
            account.append({"id": 900})
    monkeypatch.setattr(cleanup.torbox, "list_torrents", lambda: list(account))
    monkeypatch.setattr(cleanup.torbox, "check_cached", lambda _hashes: set())
    monkeypatch.setattr(cleanup.torbox, "add_magnet", add)
    monkeypatch.setattr(cleanup.torbox, "wait_until_ready", lambda _hash: {"id": 900})
    def generate(_item):
        if new.exists():
            return 0
        new.write_text("torrent_id=900")
        return 1
    monkeypatch.setattr(cleanup.strm_generator, "process_torrent", generate)
    monkeypatch.setattr(cleanup.strm_generator, "_delete_spore_stubs", lambda _path: None)
    monkeypatch.setattr(cleanup.strm_generator, "run_and_refresh", lambda **_kwargs: None)
    monkeypatch.setattr(cleanup.media_servers, "mark_deleted", lambda _path: None)
    refreshes = []
    monkeypatch.setattr(cleanup.jellyfin, "refresh_library", lambda: refreshes.append(1))
    monkeypatch.setattr(cleanup.time, "sleep", lambda _delay: None)
    try:
        cleanup._run_cleanup_locked()
        assert old.exists() and new.exists()
        assert refreshes == [1]
        cleanup._run_cleanup_locked()
        assert not old.exists()
        assert new.exists() and new.read_text() == "torrent_id=900"
        assert len(additions) == 1
        cleanup._run_cleanup_locked()
        assert len(additions) == 1 and new.exists()
    finally:
        conn.close()


def test_failed_repairs_are_paused_for_three_days(monkeypatch, tmp_path):
    conn = sqlite3.connect(tmp_path / "failures.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db._DDL)
    @contextmanager
    def connect():
        yield conn
    monkeypatch.setattr(db, "_connect", connect)
    monkeypatch.setattr(cleanup, "db", db)
    try:
        run_id = db.insert_cleanup_run()
        db.insert_repair_item(run_id, "recent.strm", None, None, None, None, "failed", "invented")
        db.insert_repair_item(run_id, "old.strm", None, None, None, None, "failed", "invented")
        conn.execute("UPDATE repair_items SET created_at=datetime('now', '-73 hours') WHERE path='old.strm'")
        assert cleanup._recently_failed_paths() == {"recent.strm"}
    finally:
        conn.close()


def test_series_search_uses_show_folder_not_season(monkeypatch, tmp_path):
    media = tmp_path / "media"
    folder = media / "series" / "Synthetic Show" / "Season 01"
    folder.mkdir(parents=True)
    original = folder / "episode.S03E05.strm"
    original.write_text("torrent_id=5")
    names = []
    monkeypatch.setattr(cleanup, "MEDIA_PATH", media)
    monkeypatch.setattr(cleanup, "db", SimpleNamespace(insert_repair_item=lambda *_args: None))
    monkeypatch.setattr(cleanup, "_parse_folder_name", lambda name: (name, None))
    monkeypatch.setattr(cleanup, "_resolve_imdb", lambda title, *_args: names.append(title))
    assert cleanup._repair_strm(original, 1, []) == "failed"
    assert names == ["Synthetic Show"]


def test_series_repair_searches_requested_episode(monkeypatch, tmp_path):
    media = tmp_path / "media"
    folder = media / "series" / "Synthetic Show" / "Season 03"
    folder.mkdir(parents=True)
    original = folder / "Synthetic.Show.S03E05.strm"
    original.write_text("torrent_id=5")
    calls = []
    monkeypatch.setattr(cleanup, "MEDIA_PATH", media)
    monkeypatch.setattr(cleanup, "db", SimpleNamespace(insert_repair_item=lambda *_args: None))
    monkeypatch.setattr(cleanup, "_resolve_imdb", lambda *_args: "tt1234567")
    monkeypatch.setattr(cleanup, "_fetch_candidates", lambda *args, **kwargs: calls.append((args, kwargs)) or [])
    assert cleanup._repair_strm(original, 1, []) == "failed"
    assert calls[0][1] == {"season": 3, "episode": 5}


def test_series_repair_without_episode_never_searches(monkeypatch, tmp_path):
    media = tmp_path / "media"
    folder = media / "series" / "Synthetic Show" / "Season 03"
    folder.mkdir(parents=True)
    original = folder / "Synthetic.Show.strm"
    original.write_text("torrent_id=5")
    items, calls = [], []
    monkeypatch.setattr(cleanup, "MEDIA_PATH", media)
    monkeypatch.setattr(cleanup, "db", SimpleNamespace(insert_repair_item=lambda *args: items.append(args)))
    monkeypatch.setattr(cleanup, "_resolve_imdb", lambda *_args: "tt1234567")
    monkeypatch.setattr(cleanup, "_fetch_candidates", lambda *args, **kwargs: calls.append(args) or [])
    assert cleanup._repair_strm(original, 1, []) == "failed"
    assert calls == []
    assert items[0][-2:] == ("failed", "episode number not found")


def test_series_candidate_providers_receive_requested_episode(monkeypatch):
    import sys
    calls = []
    def fetch(provider):
        def inner(*args, **kwargs):
            calls.append((provider, kwargs))
            return []
        return inner
    monkeypatch.setitem(sys.modules, "mediafusion", SimpleNamespace(fetch_streams=fetch("mediafusion")))
    monkeypatch.setitem(sys.modules, "prowlarr", SimpleNamespace(fetch_streams=fetch("prowlarr")))
    monkeypatch.setitem(sys.modules, "release_sanity", SimpleNamespace(series_identity=lambda *_: None))
    monkeypatch.setattr(cleanup, "_settings", {"ZILEAN_ENABLED": True})
    monkeypatch.setattr(cleanup.zilean, "fetch_streams", fetch("zilean"))
    monkeypatch.setattr(cleanup.torrentio, "fetch_streams", fetch("torrentio"))
    monkeypatch.setattr(cleanup.torrentio, "rank_streams", lambda rows, **kwargs: rows)
    cleanup._fetch_candidates("tt1234567", "Synthetic", "series", season=3, episode=5)
    assert {name for name, _ in calls} == {"zilean", "torrentio", "mediafusion", "prowlarr"}
    assert all(data["season"] == 3 and data["episode"] == 5 for _, data in calls)
