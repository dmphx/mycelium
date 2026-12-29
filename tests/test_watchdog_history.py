"""Invented activity histories for the scheduled watchdog."""
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import sqlite3

import watchdog


def test_last_success_is_found_behind_unrelated_activity(monkeypatch, tmp_path):
    path = Path(__file__).resolve().parents[1] / 'db.py'
    spec = importlib.util.spec_from_file_location('watchdog_test_db', path)
    db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(db)
    conn = sqlite3.connect(tmp_path / 'history.db', isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE activity_log (id INTEGER PRIMARY KEY, event TEXT, title TEXT, message TEXT, success INTEGER, created_at TEXT)')
    conn.execute("INSERT INTO activity_log VALUES (1,'added','invented','',1,datetime('now','-26 hours'))")
    conn.executemany("INSERT INTO activity_log (event,success,created_at) VALUES ('checked',1,datetime('now'))", [()] * 60)
    @contextmanager
    def connect():
        yield conn
    monkeypatch.setattr(db, '_connect', connect)
    monkeypatch.setattr(watchdog, 'db', db)
    try:
        age = watchdog._last_success_age_hours()
        assert age is not None and 25.9 <= age < 26.1
    finally:
        conn.close()
