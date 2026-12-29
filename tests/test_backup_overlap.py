"""Invented concurrent backup calls without a running service."""
from datetime import datetime
import threading

import backup


def test_manual_and_scheduled_backup_do_not_write_same_destination(monkeypatch, tmp_path):
    class FixedClock:
        @staticmethod
        def utcnow():
            return datetime(2027, 1, 2, 3, 4, 5)
    source = tmp_path / 'source.db'
    source.write_bytes(b'invented')
    monkeypatch.setattr(backup, 'DB_PATH', str(source))
    monkeypatch.setattr(backup, '_BACKUP_DIR', tmp_path / 'backups')
    monkeypatch.setattr(backup, 'datetime', FixedClock)
    entered, release = threading.Event(), threading.Event()
    calls, results = [], []
    def snapshot(_source, destination):
        calls.append(destination)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        destination.write_bytes(b'invented')
    monkeypatch.setattr(backup, '_snapshot_db', snapshot)
    worker = threading.Thread(target=lambda: results.append(backup.run()))
    worker.start()
    try:
        assert entered.wait(5)
        assert backup.run() is None
        assert len(calls) == 1
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert len(results) == 1 and results[0].is_file()


def test_two_backups_in_one_second_do_not_replace_the_first(monkeypatch, tmp_path):
    class FixedClock:
        @staticmethod
        def utcnow():
            return datetime(2027, 1, 2, 3, 4, 5)
    source = tmp_path / 'source.db'
    source.write_bytes(b'invented')
    monkeypatch.setattr(backup, 'DB_PATH', str(source))
    monkeypatch.setattr(backup, '_BACKUP_DIR', tmp_path / 'backups')
    monkeypatch.setattr(backup, 'datetime', FixedClock)
    calls = []
    def snapshot(_source, destination):
        calls.append(1)
        destination.write_bytes(str(len(calls)).encode())
    monkeypatch.setattr(backup, '_snapshot_db', snapshot)
    first = backup.run()
    assert first.read_bytes() == b'1'
    assert backup.run() is None
    assert first.read_bytes() == b'1'


def test_sqlite_snapshot_is_complete(monkeypatch, tmp_path):
    import sqlite3
    source = tmp_path / 'source.db'
    conn = sqlite3.connect(source)
    conn.execute('CREATE TABLE sample (value TEXT)')
    conn.execute('INSERT INTO sample VALUES (?)', ('invented',))
    conn.commit()
    conn.close()
    monkeypatch.setattr(backup, 'DB_PATH', str(source))
    monkeypatch.setattr(backup, '_BACKUP_DIR', tmp_path / 'backups')
    saved = backup.run()
    assert saved is not None
    copy = sqlite3.connect(saved)
    try:
        assert copy.execute('SELECT value FROM sample').fetchall() == [('invented',)]
    finally:
        copy.close()


def test_failed_snapshot_is_not_listed(monkeypatch, tmp_path):
    source = tmp_path / 'source.db'
    source.write_bytes(b'invented')
    monkeypatch.setattr(backup, 'DB_PATH', str(source))
    monkeypatch.setattr(backup, '_BACKUP_DIR', tmp_path / 'backups')
    def fail(_source, destination):
        destination.write_bytes(b'partial')
        raise OSError('invented failure')
    monkeypatch.setattr(backup, '_snapshot_db', fail)
    assert backup.run() is None
    assert backup.list_backups() == []
    assert list(backup._BACKUP_DIR.iterdir()) == []


def test_backup_does_not_require_hard_links(monkeypatch, tmp_path):
    source = tmp_path / 'source.db'; source.write_bytes(b'invented')
    monkeypatch.setattr(backup, 'DB_PATH', str(source))
    monkeypatch.setattr(backup, '_BACKUP_DIR', tmp_path / 'backups')
    monkeypatch.setattr(backup.os, 'link', lambda *_args: (_ for _ in ()).throw(PermissionError('invented')))
    monkeypatch.setattr(backup, '_snapshot_db', lambda _source, dest: dest.write_bytes(b'invented'))
    saved = backup.run()
    assert saved is not None and saved.read_bytes() == b'invented'


def test_backup_removes_only_abandoned_staging_files(monkeypatch, tmp_path):
    source = tmp_path / 'source.db'; source.write_bytes(b'invented')
    folder = tmp_path / 'backups'; folder.mkdir()
    stale = folder / '.backup-invented.tmp'; stale.write_bytes(b'partial')
    unrelated = folder / '.other-invented.tmp'; unrelated.write_bytes(b'keep')
    monkeypatch.setattr(backup, 'DB_PATH', str(source))
    monkeypatch.setattr(backup, '_BACKUP_DIR', folder)
    monkeypatch.setattr(backup, '_snapshot_db', lambda _source, dest: dest.write_bytes(b'complete'))
    assert backup.run() is not None
    assert not stale.exists()
    assert unrelated.read_bytes() == b'keep'
