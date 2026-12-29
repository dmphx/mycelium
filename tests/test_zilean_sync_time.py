"""Synthetic sync clocks, with all downloads replaced by an empty local archive."""
from datetime import datetime, timezone
import os
import sqlite3
import time
import zipfile

import pytest
import zilean_index


@pytest.mark.parametrize('zone', ['America/Phoenix', 'Asia/Tokyo', 'UTC'])
@pytest.mark.parametrize('age_hours,expected', [(5, 'skipped_recent'), (7, 'ok')])
def test_sync_interval_uses_utc_database_time(monkeypatch, tmp_path, zone, age_hours, expected):
    previous = os.environ.get('TZ')
    monkeypatch.setenv('TZ', zone)
    time.tzset()
    conn = sqlite3.connect(tmp_path / 'index.db', isolation_level=None)
    conn.row_factory = sqlite3.Row
    zilean_index._init_schema(conn)
    now = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc).timestamp()
    last = datetime.fromtimestamp(now - age_hours * 3600, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    conn.execute('UPDATE sync_state SET last_synced_at=? WHERE id=1', (last,))
    monkeypatch.setattr(zilean_index, '_connect', lambda: conn)
    monkeypatch.setattr(zilean_index.time, 'time', lambda: now)
    def download(_url, dest):
        with zipfile.ZipFile(dest, 'w'):
            pass
    monkeypatch.setattr(zilean_index, '_download', download)
    try:
        assert zilean_index.sync(min_interval_hours=6)['status'] == expected
    finally:
        conn.close()
        if previous is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = previous
        time.tzset()
