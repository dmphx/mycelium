"""Catbox clean-up: a torrent shared by several titles is only released when
none of them is in use (season packs)."""
import importlib
import sys

import pytest


@pytest.fixture
def real(tmp_path, monkeypatch):
    """Real db and catbox on an empty database; TorBox is a recorder."""
    import config
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "requests.db"))
    for name in ("db", "settings", "torbox", "catbox"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    db = importlib.import_module("db")
    monkeypatch.setitem(sys.modules, "db", db)
    settings = importlib.import_module("settings")
    monkeypatch.setitem(sys.modules, "settings", settings)
    torbox = importlib.import_module("torbox")
    monkeypatch.setitem(sys.modules, "torbox", torbox)
    catbox = importlib.import_module("catbox")
    monkeypatch.setitem(sys.modules, "catbox", catbox)
    db.init()
    deleted = []
    monkeypatch.setattr(torbox, "delete_torrent",
                        lambda torrent_id: deleted.append(torrent_id) or True)
    monkeypatch.setattr(torbox, "find_by_id", lambda torrent_id: None)
    return db, catbox, deleted


def _item(db, token, torbox_id, played_days_ago=None, created_days_ago=90):
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO virtual_items (token, info_hash, magnet, title, media_type,"
            " torbox_id, last_played, created_at) VALUES (?, ?, 'm', 't', 'series', ?,"
            " CASE WHEN ? IS NULL THEN NULL ELSE datetime('now', '-' || ? || ' days') END,"
            " datetime('now', '-' || ? || ' days'))",
            (token, f"{torbox_id or 0:040x}", torbox_id,
             played_days_ago, played_days_ago, created_days_ago))


def _torbox_id(db, token):
    return db.get_virtual_item(token)["torbox_id"]


def test_shared_torrent_stays_while_one_title_is_in_use(real):
    db, catbox, deleted = real
    _item(db, "idle-episode", 7, played_days_ago=40)
    _item(db, "never-played", 7)
    _item(db, "watched-now", 7, played_days_ago=0)
    assert catbox.release_idle() == 0
    assert deleted == []
    assert _torbox_id(db, "watched-now") == 7
    assert _torbox_id(db, "idle-episode") == 7


def test_new_title_keeps_a_shared_torrent(real):
    db, catbox, deleted = real
    _item(db, "old", 7, played_days_ago=40)
    _item(db, "just-added", 7, created_days_ago=0)
    assert catbox.release_idle() == 0
    assert deleted == []


def test_shared_torrent_is_released_when_all_titles_are_idle(real):
    db, catbox, deleted = real
    _item(db, "first", 7, played_days_ago=40)
    _item(db, "second", 7)
    assert catbox.release_idle() == 2
    assert set(deleted) == {7}
    assert _torbox_id(db, "first") is None
    assert _torbox_id(db, "second") is None


def test_single_idle_and_busy_titles_behave_as_before(real):
    db, catbox, deleted = real
    _item(db, "idle", 1, played_days_ago=40)
    _item(db, "busy", 2, played_days_ago=0)
    _item(db, "unclaimed", None, played_days_ago=40)
    assert catbox.release_idle() == 1
    assert deleted == [1]
    assert _torbox_id(db, "busy") == 2
