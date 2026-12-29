"""An invented collision between two background request paths."""
import sys
from types import SimpleNamespace

import locks
import upgrader


def test_wanted_recheck_waits_for_existing_item_work(monkeypatch):
    calls, removed = [], []
    row = {'imdb_id': 'tt1234567', 'title': 'Synthetic'}
    processor = SimpleNamespace(
        _process_movie=lambda req: (calls.append(req.imdb_id) or True, SimpleNamespace(quality='1080p')),
        _WANTED={}, RateLimited=type('SyntheticRateLimit', (Exception,), {}))
    monkeypatch.setitem(sys.modules, 'processor', processor)
    monkeypatch.setitem(sys.modules, 'indexer_backoff', SimpleNamespace(remaining=lambda: 0))
    monkeypatch.setattr(upgrader, 'db', SimpleNamespace(get_wanted_movies=lambda limit: [row],
        remove_wanted_movie=removed.append, touch_wanted_movie=lambda _id: None,
        log_activity=lambda *_args: None))
    monkeypatch.setattr(upgrader, 'playback_guard', SimpleNamespace(defer=lambda _name: False))
    monkeypatch.setattr(upgrader, 'torbox', SimpleNamespace(createtorrent_usage=lambda: {'count': 0},
        _CREATETORRENT_LIMIT_HOUR=60))
    monkeypatch.setattr(upgrader, 'jellyfin', SimpleNamespace(refresh_library=lambda: None))
    monkeypatch.setattr(upgrader, '_wanted_movie_is_pending', lambda _id: True)
    monkeypatch.setenv('WANTED_MOVIE_DELAY_SEC', '0')
    with locks.imdb_mutex(row['imdb_id'], blocking=False) as held:
        assert held
        assert upgrader.recheck_wanted() == 0
        assert calls == [] and removed == []
    assert upgrader.recheck_wanted() == 1
    assert calls == [row['imdb_id']] and removed == [row['imdb_id']]
    def fail(_req):
        raise RuntimeError('invented failure')
    processor._process_movie = fail
    assert upgrader.recheck_wanted() == 0
    with locks.imdb_mutex(row['imdb_id'], blocking=False) as held:
        assert held


def test_wanted_recheck_skips_item_removed_after_batch_was_read(monkeypatch, tmp_path):
    import sqlite3
    from contextlib import contextmanager
    row = {'imdb_id': 'tt1234567', 'title': 'Synthetic'}
    conn = sqlite3.connect(tmp_path / 'wanted.db')
    conn.execute('CREATE TABLE wanted_movies (imdb_id TEXT PRIMARY KEY)')
    @contextmanager
    def connect():
        yield conn
    calls = []
    processor = SimpleNamespace(
        _process_movie=lambda req: (calls.append(req.imdb_id) or True, SimpleNamespace(quality='1080p')),
        _WANTED={}, RateLimited=type('SyntheticRateLimit', (Exception,), {}))
    monkeypatch.setitem(sys.modules, 'processor', processor)
    monkeypatch.setitem(sys.modules, 'indexer_backoff', SimpleNamespace(remaining=lambda: 0))
    monkeypatch.setattr(upgrader, 'db', SimpleNamespace(get_wanted_movies=lambda limit: [row],
        _connect=connect, remove_wanted_movie=lambda _id: None, touch_wanted_movie=lambda _id: None,
        log_activity=lambda *_args: None))
    monkeypatch.setattr(upgrader, 'playback_guard', SimpleNamespace(defer=lambda _name: False))
    monkeypatch.setattr(upgrader, 'torbox', SimpleNamespace(createtorrent_usage=lambda: {'count': 0},
        _CREATETORRENT_LIMIT_HOUR=60))
    monkeypatch.setattr(upgrader, 'jellyfin', SimpleNamespace(refresh_library=lambda: None))
    monkeypatch.setenv('WANTED_MOVIE_DELAY_SEC', '0')
    try:
        assert upgrader.recheck_wanted() == 0
        assert calls == []
        conn.execute('INSERT INTO wanted_movies VALUES (?)', (row['imdb_id'],))
        conn.commit()
        assert upgrader.recheck_wanted() == 1
        assert calls == [row['imdb_id']]
    finally:
        conn.close()
