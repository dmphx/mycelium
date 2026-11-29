"""Failed starts cannot renew a historical gate without observed progress."""
import importlib.util
from pathlib import Path
import socket
import subprocess
import sys
import types

import pytest
import playback_guard as gate

ROOT = Path(__file__).resolve().parents[1]
_guard_active = [False]


def _no_transport(event, args):
    if _guard_active[0] and event in {'subprocess.Popen', 'os.system', 'os.posix_spawn',
                                    'os.fork', 'os.kill', 'os.killpg', 'socket.connect',
                                    'socket.getaddrinfo', 'urllib.Request'}:
        raise PermissionError('playback regression transport guard')


sys.addaudithook(_no_transport)


@pytest.fixture
def db(tmp_path, monkeypatch):
    _guard_active[0] = True
    spec = importlib.util.spec_from_file_location('progress_db', ROOT / 'db.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'DB_PATH', str(tmp_path / 'progress.db'))
    monkeypatch.setitem(sys.modules, 'db', module)
    module.init()
    gate._cached_until = 0
    try:
        yield module
    finally:
        conn = getattr(module._tls, 'conn', None)
        if conn is not None:
            conn.close()
        gate._cached_until = 0
        _guard_active[0] = False


def record(db, event='event', offset=None):
    return db.record_plex_playback_event(event, 'session-' + event, 'rating', 'player', None,
                                        view_offset_ms=offset)


def test_many_failed_starts_do_not_create_recent_progress(db, monkeypatch):
    for index in range(40):
        record(db, str(index), 0)
        record(db, str(index), 0)
    monkeypatch.setattr(gate, '_plex_active', lambda: False)
    assert db.recent_plex_playback() is False
    assert gate.active(force=True) is False


def test_old_signature_failed_starts_do_not_deadlock_recovery(db, monkeypatch):
    # This exact boundary also runs on the parent API without new kwargs.
    for index in range(40):
        db.record_plex_playback_event(str(index), 'session-' + str(index), 'rating', 'player', None)
    monkeypatch.setattr(gate, '_plex_active', lambda: False)
    assert gate.active(force=True) is False


def test_repeated_sightings_cannot_extend_expired_progress(db):
    record(db, offset=0)
    record(db, offset=7000)
    assert db.recent_plex_playback() is True
    with db._connect() as conn:
        conn.execute("UPDATE plex_playback_events SET last_progress_at=datetime('now','-700 seconds')")
    for _ in range(40):
        record(db, offset=7000)
    assert db.recent_plex_playback() is False
    record(db, offset=8000)
    assert db.recent_plex_playback() is True


@pytest.mark.parametrize('offset', [None, -1, True, 1.5, '8000', 2**63])
def test_invalid_offsets_do_not_prove_progress(db, offset):
    record(db, offset=0)
    record(db, offset=offset)
    assert db.recent_plex_playback() is False


def test_first_positive_offset_and_seek_back_are_not_progress(db):
    record(db, offset=7000)
    assert db.recent_plex_playback() is False
    record(db, offset=3000)
    assert db.recent_plex_playback() is False
    record(db, offset=4000)
    assert db.recent_plex_playback() is True


@pytest.mark.parametrize('state', ['playing', 'paused', 'buffering'])
def test_live_sessions_remain_protected_without_history(db, monkeypatch, state):
    monkeypatch.setenv('PLEX_URL', 'https://plex.test')
    monkeypatch.setenv('PLEX_TOKEN', 'synthetic')
    body = ('<MediaContainer size="1"><Video><Player state="' + state + '"/></Video></MediaContainer>').encode()
    monkeypatch.setattr(gate.requests, 'get', lambda *a, **kw: types.SimpleNamespace(status_code=200, content=body))
    assert gate.active(force=True) is True


@pytest.mark.parametrize('body', [b'<wrong size="0"/>', b'<MediaContainer/>',
                                  b'<MediaContainer size="0"><Video/></MediaContainer>',
                                  b'<MediaContainer size="1"><Video><Player state="unknown"/></Video></MediaContainer>',
                                  b'not xml'])
def test_unknown_live_answers_still_fail_closed(db, monkeypatch, body):
    monkeypatch.setenv('PLEX_URL', 'https://plex.test')
    monkeypatch.setenv('PLEX_TOKEN', 'synthetic')
    monkeypatch.setattr(gate.requests, 'get', lambda *a, **kw: types.SimpleNamespace(status_code=200, content=body))
    assert gate.active(force=True) is True


def test_legacy_rows_and_repeated_migration_are_preserved(db):
    with db._connect() as conn:
        conn.execute('DROP TABLE plex_playback_events')
        conn.execute("CREATE TABLE plex_playback_events(event_id TEXT PRIMARY KEY,session_id TEXT NOT NULL,rating_key TEXT NOT NULL,player_id TEXT,token TEXT,first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL,queued_at TEXT)")
        conn.execute("INSERT INTO plex_playback_events VALUES('legacy','s','r','p','t','2026-11-01','2026-11-28','2026-11-28')")
        before = tuple(conn.execute('SELECT * FROM plex_playback_events').fetchone())
    db.init()
    db.init()
    with db._connect() as conn:
        row = conn.execute('SELECT * FROM plex_playback_events').fetchone()
        assert tuple(row)[:8] == before
        assert row['last_view_offset_ms'] is None and row['last_progress_at'] is None
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    assert db.recent_plex_playback() is False


def test_poll_persists_actual_server_offset_progress(db, monkeypatch):
    spec = importlib.util.spec_from_file_location('progress_poll', ROOT / 'enrichment.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'enabled', lambda: True)
    monkeypatch.setattr(module, '_session_part_path', lambda node: None)
    values = iter([0, 7000])
    def response(*args, **kwargs):
        body = ('<MediaContainer size="1"><Video ratingKey="r" viewOffset="' + str(next(values)) + '"><Player state="playing"/><Session id="s"/></Video></MediaContainer>').encode()
        return types.SimpleNamespace(content=body, raise_for_status=lambda: None)
    monkeypatch.setattr(module, '_plex_request', response)
    assert module.poll_plex_sessions()['status'] == 'ok'
    assert db.recent_plex_playback() is False
    assert module.poll_plex_sessions()['status'] == 'ok'
    assert db.recent_plex_playback() is True


def test_transport_guard_is_active(db):
    for argv in [['ssh', 'unraid', 'true'], ['docker', 'ps']]:
        with pytest.raises(PermissionError):
            subprocess.run(argv)
    with pytest.raises(OSError, match=r"^(playback regression transport guard|ci_offline_guard: network lookup to 'api\.torbox\.app' refused)$"):
        socket.getaddrinfo('api.torbox.app', 443)
    plugin = sys.modules.get('tools.ci_offline_guard')
    lookup = plugin._real_getaddrinfo if plugin is not None else socket.getaddrinfo
    with pytest.raises(PermissionError, match='^playback regression transport guard$'):
        lookup('api.torbox.app', 443)
