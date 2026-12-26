"""Release-swap regressions using real SQLite and owned temporary metadata."""
import importlib.util
import ast
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import types

import pytest

import config
import spore_metadata as metadata

ROOT = Path(__file__).resolve().parents[1]
_guard_active = [False]


def _transport_guard(event, args):
    if _guard_active[0] and event in {'subprocess.Popen', 'os.system', 'os.posix_spawn',
                                    'os.fork', 'os.kill', 'os.killpg',
                                    'socket.connect', 'socket.getaddrinfo', 'urllib.Request'}:
        raise PermissionError('release regression transport guard')


sys.addaudithook(_transport_guard)


@pytest.fixture
def world(tmp_path, monkeypatch):
    _guard_active[0] = True
    spec = importlib.util.spec_from_file_location('release_test_db', ROOT / 'db.py')
    db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(db)
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'test.db'))
    monkeypatch.setitem(sys.modules, 'db', db)
    monkeypatch.setattr(config, 'MEDIA_PATH', str(tmp_path / 'media'))
    monkeypatch.setattr(config, 'SPORE_MEDIA_PATH', str(tmp_path / 'spore'))
    db.init()
    try:
        yield db, tmp_path
    finally:
        conn = getattr(db._tls, 'conn', None)
        if conn is not None:
            conn.close()
        _guard_active[0] = False


def seed(db, token='key', info_hash='old'):
    source = Path(config.MEDIA_PATH) / 'movies' / token / (token + '.strm')
    db.insert_virtual_item(token, info_hash, 'old-magnet', token, 'movie',
                           strm_path=str(source), file_id=3)
    db.save_spore_tracks(token, {'duration_s': 9430, 'audio': ['eac3', 'aac']})
    fsh = Path(config.SPORE_MEDIA_PATH) / '.fsh' / (token + '.fsh')
    fsh.parent.mkdir(parents=True, exist_ok=True)
    fsh.write_bytes(b'old-fsh-3862057223')
    minfo = (Path(config.SPORE_MEDIA_PATH) / source.relative_to(config.MEDIA_PATH)).with_suffix('.minfo')
    minfo.parent.mkdir(parents=True, exist_ok=True)
    minfo.write_text('token=' + token + '\nsize=3862057223\ncdn_audio_codec=eac3\n')
    stub = minfo.with_suffix('.mkv')
    stub.write_bytes(b'keep-stub')
    return fsh, minfo, stub


@pytest.mark.parametrize('route', ['upgrade', 'repoint', 'file'])
def test_release_changes_invalidate_all_three_metadata_forms(world, route):
    db, tmp = world
    fsh, minfo, stub = seed(db)
    if route == 'upgrade':
        db.update_virtual_item_upgrade('key', 'new', 'new-magnet', '1080p', 'new')
    elif route == 'repoint':
        assert db.repoint_virtual_item('key', 'old', 'new', 'new-magnet', '1080p', 'new', 3.4)
    else:
        db.update_virtual_file_id('key', 8)
    assert not fsh.exists()
    assert minfo.read_text() == 'token=key\nsize=0\n'
    assert db.load_spore_tracks('key') is None
    assert stub.read_bytes() == b'keep-stub'
    quarantine = Path(config.SPORE_MEDIA_PATH) / '.release-invalidations'
    assert sorted(p.read_bytes() for p in quarantine.glob('*/*') if p.suffix != '.json') == sorted([
        b'old-fsh-3862057223', b'token=key\nsize=3862057223\ncdn_audio_codec=eac3\n'])
    manifest = json.loads(next(quarantine.glob('*/manifest.json')).read_text())
    assert manifest['token'] == 'key'
    assert manifest['source_paths'] == [str(fsh), str(minfo)]


@pytest.mark.parametrize('route', ['upgrade', 'repoint'])
def test_release_swap_leaves_one_log_line_without_a_name(world, route, caplog):
    db, tmp = world
    seed(db, 'secret-name')
    item_id = db.get_virtual_item('secret-name')['id']
    caplog.set_level('INFO')

    def swap(new, old):
        if route == 'upgrade':
            db.update_virtual_item_upgrade('secret-name', new, 'm', '1080p', 'src')
        else:
            assert db.repoint_virtual_item('secret-name', old, new, 'm', '1080p', 'src', 1.0)

    def lines():
        found = [r.getMessage() for r in caplog.records if 'Release swap' in r.getMessage()]
        caplog.clear()
        return found

    swap('new', 'old')
    assert 'secret-name' not in caplog.text
    assert lines() == [f'Release swap: item={item_id} new_hash=yes cleared_files=2 cleared_tracks=1']
    swap('NEW', 'new')
    # The first swap left an emptied minfo behind, and no tracks.
    assert lines() == [f'Release swap: item={item_id} new_hash=no cleared_files=1 cleared_tracks=0']


@pytest.mark.parametrize('route', ['upgrade', 'repoint'])
def test_a_swap_that_did_not_happen_leaves_no_log_line(world, route, caplog):
    db, tmp = world
    fsh, minfo, stub = seed(db)
    minfo.write_text('token=foreign\nsize=1\n')
    caplog.set_level('INFO')
    if route == 'upgrade':
        with pytest.raises(ValueError):
            db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
        db.update_virtual_item_upgrade('unknown', 'new', 'm', None, None)
    else:
        with pytest.raises(ValueError):
            db.repoint_virtual_item('key', 'old', 'new', 'm', None, None, 1)
        assert db.repoint_virtual_item('key', 'not-old', 'new', 'm', None, None, 1) is False
        assert db.repoint_virtual_item('unknown', 'old', 'new', 'm', None, None, 1) is False
    assert 'Release swap' not in caplog.text


def test_wrong_compare_and_swap_preserves_all_metadata(world):
    db, tmp = world
    paths = seed(db)
    before = [p.read_bytes() for p in paths]
    assert db.repoint_virtual_item('key', 'not-old', 'new', 'm', None, None, 1) is False
    assert [p.read_bytes() for p in paths] == before
    assert db.load_spore_tracks('key')['duration_s'] == 9430


def test_other_token_and_stub_are_untouched(world):
    db, tmp = world
    seed(db)
    paths = seed(db, 'other')
    before = [p.read_bytes() for p in paths]
    db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    assert [p.read_bytes() for p in paths] == before
    assert db.get_virtual_item('other')['info_hash'] == 'old'


def test_foreign_minfo_prevents_release_swap_without_file_changes(world):
    db, tmp = world
    fsh, minfo, stub = seed(db)
    minfo.write_text('token=foreign\nsize=1\n')
    with pytest.raises(ValueError, match='another or ambiguous'):
        db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    assert db.get_virtual_item('key')['info_hash'] == 'old'
    assert fsh.exists() and minfo.read_text() == 'token=foreign\nsize=1\n'


def test_symlink_refuses_without_touching_foreign_file(world):
    db, tmp = world
    fsh, minfo, stub = seed(db)
    outside = tmp / 'outside'
    outside.write_bytes(b'foreign')
    fsh.unlink()
    fsh.symlink_to(outside)
    with pytest.raises(ValueError, match='owned regular'):
        db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    assert outside.read_bytes() == b'foreign'
    assert db.get_virtual_item('key')['info_hash'] == 'old'


def test_unchanged_file_id_does_not_discard_metadata(world):
    db, tmp = world
    fsh, minfo, stub = seed(db)
    db.update_virtual_file_id('key', 3)
    assert fsh.exists() and minfo.exists() and db.load_spore_tracks('key')


def test_stale_probe_binding_is_refused(world):
    db, tmp = world
    seed(db)
    identity = metadata.release_identity(db.get_virtual_item('key'))
    db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    with pytest.raises(ValueError, match='release changed'):
        with metadata.guarded_release('key', identity):
            db.save_spore_tracks('key', {'duration_s': 9430})
    assert db.load_spore_tracks('key') is None


def test_actual_preload_refuses_a_stale_snapshot_before_probe(world, monkeypatch):
    db, tmp = world
    import strm_generator
    seed(db)
    identity = metadata.release_identity(db.get_virtual_item('key'))
    db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    calls = []
    monkeypatch.setattr(strm_generator, '_preload_spore_locked', lambda *a: calls.append(a))
    strm_generator._preload_spore('https://cdn.test/old', 'key', expected_release=identity)
    assert calls == []


def test_actual_route_rejection_retires_inflight_marker_and_signals_waiter(world):
    db, tmp = world
    seed(db)
    expected = metadata.release_identity(db.get_virtual_item('key'))
    db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    functions = [n for n in ast.walk(ast.parse((ROOT / 'app.py').read_bytes()))
                 if isinstance(n, ast.FunctionDef) and n.name == '_build_then_probe']
    assert len(functions) == 1
    calls = []
    probing = {'key'}
    owner = object()
    owners = {'key': owner}
    ns = {'spore_metadata': metadata, 'release_snapshot': expected,
          '_build_then_probe_locked': lambda *a: calls.append(a),
          '_spore_build_lock': threading.Lock(), '_spore_probing': probing,
          '_spore_probe_owners': owners, '_spore_build_failed': {},
          'log': types.SimpleNamespace(info=lambda *a: None)}
    retire = next(n for n in ast.parse((ROOT / 'app.py').read_bytes()).body
                  if isinstance(n, ast.FunctionDef) and n.name == '_retire_spore_probe')
    exec(compile(ast.Module(body=[retire] + functions, type_ignores=[]), 'actual-route-wrapper', 'exec'), ns)
    waiter = threading.Event()
    ns['_build_then_probe']('https://cdn.test/old', 'key', owner, waiter)
    assert calls == [] and not probing and waiter.is_set()


def test_unsafe_token_has_no_filesystem_effect(world):
    db, tmp = world
    with pytest.raises(ValueError, match='unsafe Spore token'):
        metadata.invalidate({'token': '../other'})
    assert not Path(config.SPORE_MEDIA_PATH).exists()


def test_real_transport_guard_refuses_ssh_docker_and_provider(world):
    for argv in [['ssh', 'unraid', 'true'], ['docker', 'ps']]:
        with pytest.raises(PermissionError):
            subprocess.run(argv)
    # CI's outer Python wrapper can refuse before CPython emits the audit
    # event. Both guards must refuse; separately prove our own hook as well.
    with pytest.raises(PermissionError, match='release regression transport guard'):
        _transport_guard('socket.getaddrinfo', ('api.torbox.app', 443))
    with pytest.raises(OSError, match=r"^(release regression transport guard|ci_offline_guard: network lookup to 'api\.torbox\.app' refused)$"):
        socket.getaddrinfo('api.torbox.app', 443)


def test_materialization_and_builder_share_one_reentrant_release_lock(world, monkeypatch):
    import catbox
    db, tmp = world
    seed(db)
    # Fail before starting threads on the parent, which uses opposite locks.
    assert catbox._token_lock('key') is metadata.token_lock('key')
    fs_lock = next(n for n in ast.parse((ROOT / 'mp4_faststart.py').read_bytes()).body
                   if isinstance(n, ast.FunctionDef) and n.name == '_token_lock')
    ns = {'threading': threading, 'spore_metadata': metadata}
    exec(compile(ast.Module(body=[fs_lock], type_ignores=[]), 'actual-header-lock', 'exec'), ns)
    assert ns['_token_lock']('key') is metadata.token_lock('key')
    db.update_virtual_file_id('key', 8)  # Exercise locking without changing this build's source.
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, '_cache_get', lambda *a: None)
    monkeypatch.setattr(catbox, '_cache_put', lambda *a: None)
    monkeypatch.setattr(catbox, '_fail_get', lambda *a: False)
    monkeypatch.setattr(catbox, '_touch_debounced', lambda *a: None)
    monkeypatch.setattr(catbox, '_schedule_next_episode_preload', lambda *a: None)
    monkeypatch.setattr(catbox, '_materialize_locked',
                        lambda token, **kw: (db.update_virtual_file_id(token, 8) or 'https://cdn.test/new'))
    errors, done = [], []
    def work(builder):
        try:
            if builder:
                with metadata.guarded_release('key'):
                    done.append(catbox.materialize('key', record_playback=False))
            else:
                done.append(catbox.materialize('key', record_playback=False))
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=work, args=(b,), daemon=True) for b in [True, False]]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(3)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == [] and done == ['https://cdn.test/new'] * 2


def test_actual_route_binds_url_before_a_later_release_swap(world, monkeypatch):
    import catbox
    db, tmp = world
    seed(db)
    assert callable(getattr(catbox, 'materialize_bound', None))
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, 'materialize', lambda token: 'https://cdn.test/old')
    # Compile the actual route prefix, stopping immediately before build setup.
    tree = ast.parse((ROOT / 'app.py').read_bytes())
    route = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'spore_stream_proxy')
    pair = next(n for n in route.body if isinstance(n, ast.Assign) and
                any(isinstance(t, ast.Tuple) and any(isinstance(e, ast.Name) and e.id == 'release_snapshot' for e in t.elts) for t in n.targets))
    ns = {'catbox': catbox, 'token': 'key'}
    exec(compile(ast.Module(body=[pair], type_ignores=[]), 'actual-url-binding', 'exec'), ns)
    assert ns['url'] == 'https://cdn.test/old'
    assert ns['release_snapshot'] == metadata.release_identity(db.get_virtual_item('key'))
    db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    with pytest.raises(ValueError, match='release changed'):
        with metadata.guarded_release('key', ns['release_snapshot']):
            pytest.fail('old URL admitted as the new release')


def test_actual_cleanup_cannot_drop_newer_registration(world):
    tree = ast.parse((ROOT / 'app.py').read_bytes())
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_retire_spore_probe']
    assert len(funcs) == 1
    old, new = object(), object()
    owners, probing = {'key': new}, {'key'}
    ns = {'_spore_build_lock': threading.Lock(), '_spore_probe_owners': owners, '_spore_probing': probing}
    exec(compile(ast.Module(body=funcs, type_ignores=[]), 'actual-cleanup', 'exec'), ns)
    ns['_retire_spore_probe']('key', old)
    assert probing == {'key'} and owners['key'] is new
    ns['_retire_spore_probe']('key', new)
    assert probing == set() and owners == {}
    # There is only one worker finalizer; the inner probe has no retirement.
    inner = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == '_build_then_probe_locked')
    assert not any(isinstance(n, ast.Attribute) and n.attr == 'discard' for n in ast.walk(inner))


def test_release_swap_invalidates_cached_url(world, monkeypatch):
    import catbox
    db, tmp = world
    seed(db)
    monkeypatch.setattr(catbox, 'db', db)
    catbox._cache_put('key', 'https://cdn.test/old')
    assert catbox._cache_get('key')
    db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
    assert catbox._cache_get('key') is None


def test_own_transport_hook_refuses_without_ci_wrapper(world):
    # Use CPython's original lookup entry point if the CI plugin wrapped it;
    # our audit hook must refuse before any DNS/HTTP transport is attempted.
    plugin = sys.modules.get('tools.ci_offline_guard')
    lookup = plugin._real_getaddrinfo if plugin is not None else socket.getaddrinfo
    with pytest.raises(PermissionError, match='^release regression transport guard$'):
        lookup('api.torbox.app', 443)


def test_fetch_time_identity_cannot_be_rebound_by_concurrent_swap(world, monkeypatch):
    import catbox
    db, tmp = world
    seed(db)
    assert callable(getattr(catbox, 'materialize_bound', None))
    monkeypatch.setattr(catbox, 'db', db)
    fetched, attempted = threading.Event(), threading.Event()
    errors, results = [], []
    def fetch(token):
        fetched.set()
        assert attempted.wait(2)
        return 'https://cdn.test/old'
    monkeypatch.setattr(catbox, 'materialize', fetch)
    def swap():
        try:
            assert fetched.wait(2)
            attempted.set()
            db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=swap, daemon=True)
    thread.start()
    old = metadata.release_identity(db.get_virtual_item('key'))
    results.append(catbox.materialize_bound('key'))
    thread.join(3)
    assert not thread.is_alive() and not errors
    assert results == [('https://cdn.test/old', old)]
    with pytest.raises(ValueError, match='release changed'):
        with metadata.guarded_release('key', results[0][1]):
            pytest.fail('concurrent swap rebound old URL')


def test_actual_in_build_refresh_cannot_publish_old_binding(world, monkeypatch):
    import catbox
    import spore_readthrough
    db, tmp = world
    fsh, minfo, _ = seed(db)
    fsh.unlink()  # Owned temporary fixture: force the actual stale-link branch.
    spec = importlib.util.spec_from_file_location('release_real_fs', ROOT / 'mp4_faststart.py')
    fs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fs)
    fs.init(fsh.parent)
    old = metadata.release_identity(db.get_virtual_item('key'))
    reads = []
    def size(url):
        if url.endswith('/old'):
            raise fs.SporeFetchError('expired synthetic URL', status=400)
        return 2 * 1024 * 1024
    monkeypatch.setattr(fs, 'probe_size', size)
    monkeypatch.setattr(fs, '_get', lambda url, start, end, **kw: bytes.fromhex('1a45dfa3000000000000000000000000')[:end-start+1])
    def read_range(key, start, end, size, fetch):
        value = fetch(start, end)
        reads.append((key, metadata.release_identity(db.get_virtual_item('key'))))
        return value
    monkeypatch.setattr(spore_readthrough, 'read_range', read_range)
    monkeypatch.setattr(catbox, 'db', db)
    for name, value in [('_cache_get', lambda *a: None), ('_fail_get', lambda *a: False),
                        ('_record_playback_touch', lambda *a: None), ('_schedule_next_episode_preload', lambda *a: None),
                        ('_is_scan_burst', lambda *a: False)]:
        monkeypatch.setattr(catbox, name, value)
    def resolve(token, **kw):
        db.update_virtual_item_upgrade(token, 'new', 'new-magnet', '1080p', 'fallback')
        return 'https://cdn.test/new'
    monkeypatch.setattr(catbox, '_materialize_locked', resolve)
    ok = False
    try:
        with metadata.guarded_release('key', old):
            ok = fs.build_and_cache('https://cdn.test/old', 'key', source_key='key:old')
    except ValueError:
        pass
    assert not ok and not fsh.exists() and reads == []
    assert db.load_spore_tracks('key') is None
    assert metadata.release_identity(db.get_virtual_item('key')) != old
    # A subsequent natural attempt binds the new identity and succeeds; the
    # refused build does not retry under its stale key or strip the new proof.
    new = metadata.release_identity(db.get_virtual_item('key'))
    key = metadata.source_key('key', new)
    with metadata.guarded_release('key', new):
        assert fs.build_and_cache('https://cdn.test/new', 'key', source_key=key)
    assert fsh.exists() and reads and all(k.startswith(key + ':') and identity == new for k, identity in reads)


def test_same_thread_fetch_mutation_cannot_populate_range_cache(world, monkeypatch):
    import spore_readthrough
    db, tmp = world
    fsh, _, _ = seed(db)
    fsh.unlink()
    spec = importlib.util.spec_from_file_location('release_fetch_fs', ROOT / 'mp4_faststart.py')
    fs = importlib.util.module_from_spec(spec);spec.loader.exec_module(fs);fs.init(fsh.parent)
    old = metadata.release_identity(db.get_virtual_item('key'))
    monkeypatch.setattr(fs, 'probe_size', lambda *a: 2 * 1024 * 1024)
    def fetch(*a, **kw):
        db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
        return bytes.fromhex('1a45dfa3000000000000000000000000')
    monkeypatch.setattr(fs, '_get', fetch)
    cached = []
    def cache(key, start, end, size, callback):
        value = callback(start, end)
        cached.append((key, value))
        return value
    monkeypatch.setattr(spore_readthrough, 'read_range', cache)
    try:
        with metadata.guarded_release('key', old):
            assert not fs.build_and_cache('https://cdn.test/old', 'key', source_key='key:old')
    except ValueError:
        pass
    assert not fsh.exists() and cached == []


def test_stale_guard_refuses_tracks_and_stub_minfo_publication(world, monkeypatch):
    import strm_generator as sg
    db, tmp = world
    _, minfo, _ = seed(db)
    monkeypatch.setattr(sg, 'db', db)
    old = metadata.release_identity(db.get_virtual_item('key'))
    writes = []
    monkeypatch.setattr(sg, 'atomic_write_text', lambda *a, **kw: writes.append(a))
    monkeypatch.setattr(sg, 'atomic_write_bytes', lambda *a, **kw: writes.append(a))
    with pytest.raises(ValueError, match='release changed'):
        with metadata.guarded_release('key', old):
            db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
            for effect in [lambda: db.save_spore_tracks('key', {'duration_s': 9430}),
                           lambda: sg.update_minfo_preferred_audio('key', 1),
                           lambda: sg.update_stub_from_probe('key', [], [])]:
                with pytest.raises(ValueError, match='release changed'):
                    effect()
    assert writes == [] and db.load_spore_tracks('key') is None
    assert minfo.read_text() == 'token=key\nsize=0\n'


def test_rejected_public_tokens_do_not_retain_shared_locks(world, monkeypatch):
    import catbox
    db, tmp = world
    monkeypatch.setattr(catbox, 'db', db)
    before = dict(metadata._locks)
    for index in range(1000):
        assert catbox.materialize_bound('absent-public-key-' + str(index)) == (None, None)
    assert metadata._locks == before


def test_bound_materialize_revalidates_known_row_after_lock(world, monkeypatch):
    import catbox
    db, tmp = world
    monkeypatch.setattr(catbox, 'db', db)
    replies = iter([{'token': 'known-then-removed'}, None])
    monkeypatch.setattr(db, 'get_virtual_item', lambda *a: next(replies))
    calls = []
    monkeypatch.setattr(catbox, 'materialize', lambda *a: calls.append(a))
    assert catbox.materialize_bound('known-then-removed') == (None, None)
    assert not calls


def test_range_source_key_binds_file_selection_with_same_hash(world):
    old = ('same-hash', 1, 'torrent', 'torbox', None, None)
    new = ('same-hash', 2, 'torrent', 'torbox', None, None)
    assert metadata.source_key('key', old) != metadata.source_key('key', new)


@pytest.mark.parametrize('route', ['cache', 'probe'])
def test_background_url_publication_refuses_a_swapped_unproved_release(world, monkeypatch, route):
    import catbox
    import playback_guard
    import strm_generator as sg
    db, tmp = world
    seed(db)
    with db._connect() as conn:
        conn.execute("UPDATE virtual_items SET spore_tracks=NULL WHERE token='key'")
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(sg, 'db', db)
    monkeypatch.setattr(sg.settings, 'get', lambda *a: True, raising=False)
    monkeypatch.setattr(playback_guard, 'defer', lambda *a: False)
    ready = {'id': 5, 'hash': 'old', 'files': [{'id': 3, 'name': 'key.mkv', 'size': 700 * 1024 * 1024}]}
    monkeypatch.setattr(sg.torbox_mod, 'find_by_hash', lambda *a, **kw: ready, raising=False)
    monkeypatch.setattr(sg.torbox_mod, '_is_ready', lambda *a: True, raising=False)
    monkeypatch.setattr(sg, '_preload_throttled_for', lambda: 0)
    monkeypatch.setattr(sg, '_preload_requestdl_pace', lambda: None)
    probes = []
    monkeypatch.setattr(sg, '_preload_spore', lambda *a, **kw: probes.append(a))
    def resolve(*a):
        db.update_virtual_item_upgrade('key', 'new', 'new-magnet', '1080p', 'fallback')
        return 'https://cdn.test/old'
    monkeypatch.setattr(sg, '_get_stream_url', resolve)
    catbox.invalidate_url_cache('key')
    if route == 'cache':
        sg._cache_cdn_url('old', ready, 'key')
    else:
        sg.probe_pending_stubs()
    assert db.get_virtual_item('key')['info_hash'] == 'new'  # The seam really ran.
    assert catbox._cache_get('key') is None and probes == []


def test_fsh_final_rename_rechecks_after_temporary_write(world, monkeypatch):
    db, tmp = world
    fsh, _, _ = seed(db)
    fsh.unlink()
    spec = importlib.util.spec_from_file_location('release_rename_fs', ROOT / 'mp4_faststart.py')
    fs = importlib.util.module_from_spec(spec);spec.loader.exec_module(fs);fs.init(fsh.parent)
    old = metadata.release_identity(db.get_virtual_item('key'))
    monkeypatch.setattr(fs, 'probe_size', lambda *a: 2 * 1024 * 1024)
    monkeypatch.setattr(fs, '_get', lambda *a, **kw: bytes.fromhex('1a45dfa3000000000000000000000000'))
    original = Path.write_bytes
    def write_then_swap(path, value):
        result = original(path, value)
        if path == fsh.with_suffix('.tmp'):
            db.update_virtual_item_upgrade('key', 'new', 'm', None, None)
        return result
    monkeypatch.setattr(Path, 'write_bytes', write_then_swap)
    ok = False
    try:
        with metadata.guarded_release('key', old):
            ok = fs.build_and_cache('https://cdn.test/old', 'key')
    except ValueError:
        pass
    assert not ok and not fsh.exists()
    assert fsh.with_suffix('.tmp').is_file()  # Preserve the owned unfinished evidence.


def test_hot_bound_cache_does_not_wait_for_background_probe(world, monkeypatch):
    import catbox
    import time
    db, tmp = world
    seed(db)
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, '_record_playback_touch', lambda *a: None)
    catbox._cache_put('key', 'https://cdn.test/current')
    held, release, complete = threading.Event(), threading.Event(), threading.Event()
    results, errors = [], []
    def probe():
        try:
            with metadata.guarded_release('key'):
                held.set()
                release.wait(30)
        except Exception as exc:
            errors.append(exc)
    def read():
        start = time.monotonic()
        try:
            results.append((catbox.materialize_bound('key'), time.monotonic() - start))
        except Exception as exc:
            errors.append(exc)
        finally:
            complete.set()
    owner = threading.Thread(target=probe, daemon=True);owner.start()
    assert held.wait(1)
    reader = threading.Thread(target=read, daemon=True);reader.start()
    try:
        # The probe holds the lock for up to 30 s, so 5 s tells waiting from not waiting,
        # and one slow disk access of a busy machine is not taken for waiting.
        assert complete.wait(5), 'cached resolution waited for the held read-only probe'
        assert not release.is_set() and owner.is_alive()
    finally:
        release.set();owner.join(1);reader.join(1)
    assert not errors and not owner.is_alive() and not reader.is_alive()
    assert results[0][0][0] == 'https://cdn.test/current' and results[0][1] < 5


@pytest.mark.parametrize('kind', ['stale', 'file', 'provider', 'expired', 'unbound', 'legacy', 'proof'])
def test_invalid_cache_entry_requires_the_locked_path(world, monkeypatch, kind):
    import catbox
    import time
    db, tmp = world
    seed(db)
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, '_record_playback_touch', lambda *a: None)
    current = metadata.release_identity(db.get_virtual_item('key'))
    entry = ('https://cdn.test/stale', time.monotonic() + 60, None, current)
    if kind == 'stale':
        entry = (*entry[:3], ('other-hash', *current[1:]))
    elif kind == 'file':
        entry = (*entry[:3], (current[0], 999, *current[2:]))
    elif kind == 'provider':
        entry = (*entry[:3], (*current[:3], 'other-provider', *current[4:]))
    elif kind == 'expired':
        entry = (entry[0], time.monotonic() - 1, *entry[2:])
    elif kind == 'unbound':
        entry = (*entry[:3], None)
    elif kind == 'legacy':
        entry = entry[:2]
    else:
        entry = (entry[0], entry[1], 'wrong-proof', entry[3])
    catbox._url_cache['key'] = entry
    locked = []
    original = catbox._token_lock
    def lock(token):
        locked.append(token)
        return original(token)
    monkeypatch.setattr(catbox, '_token_lock', lock)
    monkeypatch.setattr(catbox, 'materialize', lambda token: 'https://cdn.test/fresh')
    assert catbox.materialize_bound('key') == ('https://cdn.test/fresh', current)
    assert locked == ['key']


def test_cache_entry_identity_not_url_equality_survives_aba(world, monkeypatch):
    import catbox
    db, tmp = world
    seed(db)
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, '_record_playback_touch', lambda *a: None)
    same_url = 'https://cdn.test/shared-locator'
    a = metadata.release_identity(db.get_virtual_item('key'))
    catbox._cache_put('key', same_url)
    db.update_virtual_item_upgrade('key', 'B', 'm', None, None)
    catbox._cache_put('key', same_url)
    b_entry = catbox._url_cache['key']
    db.update_virtual_item_upgrade('key', 'old', 'old-magnet', None, None)
    db.update_virtual_file_id('key', 3)
    assert metadata.release_identity(db.get_virtual_item('key')) == a
    # Retain B's stale entry after A->B->A. The text of its URL is identical;
    # only a join to the full stored release identity can refuse it.
    catbox._url_cache['key'] = b_entry
    calls = []
    monkeypatch.setattr(catbox, 'materialize', lambda token: calls.append(token) or 'https://cdn.test/rebound-A')
    assert catbox.materialize_bound('key') == ('https://cdn.test/rebound-A', a)
    assert calls == ['key']


def test_bound_cache_rechecks_row_after_reading_entry(world, monkeypatch):
    import catbox
    db, tmp = world
    seed(db)
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, '_record_playback_touch', lambda *a: None)
    item = db.get_virtual_item('key')
    catbox._cache_put('key', 'https://cdn.test/A')
    changed = {**item, 'info_hash': 'B'}
    answers = iter([item, changed, changed, changed])
    monkeypatch.setattr(db, 'get_virtual_item', lambda *a: next(answers))
    monkeypatch.setattr(catbox, 'materialize', lambda *a: 'https://cdn.test/B')
    assert catbox.materialize_bound('key') == ('https://cdn.test/B', metadata.release_identity(changed))


def _fsh_fixture(world, monkeypatch):
    import struct
    db, tmp = world
    db.insert_virtual_item('fsh-key', 'A', 'mA', 'title', 'movie', file_id=3)
    spec = importlib.util.spec_from_file_location('release_bound_fsh', ROOT / 'mp4_faststart.py')
    fs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fs)
    monkeypatch.setitem(sys.modules, 'mp4_faststart', fs)
    fs.init(Path(config.SPORE_MEDIA_PATH) / '.fsh')
    monkeypatch.setattr(fs, 'probe_size', lambda url: 131072 if url.endswith('/B') else 524288)
    # MKV magic exercises the actual redirect-sentinel builder, not a fake load.
    monkeypatch.setattr(fs, '_get', lambda url, start, end, **kw:
                        bytes.fromhex('1a45dfa3000000000000000000000000')[:end-start+1])
    return db, fs, metadata.release_identity(db.get_virtual_item('fsh-key'))


def test_actual_http_fsh_aba_never_persists_intermediate_header_size(world, monkeypatch):
    import catbox
    import cachetools
    import logging
    import re
    from flask import Flask, request, abort, Response, stream_with_context, send_file
    import spore_readthrough
    db, fs, identity_a = _fsh_fixture(world, monkeypatch)
    monkeypatch.setattr(catbox, 'db', db)
    monkeypatch.setattr(catbox, '_record_playback_touch', lambda *a: None)
    catbox._cache_put('fsh-key', 'https://cdn.test/A')
    original, first = fs.load, [True]
    def interleave(token):
        if not first[0]:
            return original(token)
        first[0] = False
        db.update_virtual_item_upgrade(token, 'B', 'mB', None, None)
        with metadata.guarded_release(token):
            assert fs.build_and_cache('https://cdn.test/B', token)
        info_b = original(token)
        assert info_b['cdn_size'] == 131072
        db.update_virtual_item_upgrade(token, 'A', 'mA', None, None)
        db.update_virtual_file_id(token, 3)
        assert metadata.release_identity(db.get_virtual_item(token)) == identity_a
        return info_b
    monkeypatch.setattr(fs, 'load', interleave)
    monkeypatch.setattr(fs, 'fetch_range', lambda url, start, end, **kw: b'A' * (end-start+1))
    app = Flask('actual-fsh-aba')
    tree = ast.parse((ROOT / 'app.py').read_bytes())
    names = {'_parse_byte_range', '_spore_source_key', 'spore_stream_proxy'}
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = dict(app=app, request=request, abort=abort, Response=Response,
              stream_with_context=stream_with_context, send_file=send_file,
              threading=threading, re=re, db=db, catbox=catbox,
              enrichment=types.SimpleNamespace(local_stream_path=lambda t: None),
              _enqueue_flip=lambda t: None, _spore_build_lock=threading.Lock(),
              _spore_cold_sizes=cachetools.TTLCache(maxsize=10000, ttl=60),
              _spore_probing={'fsh-key'}, _spore_probe_owners={},
              _spore_build_failed=cachetools.TTLCache(maxsize=10000, ttl=30),
                  _SPORE_FIRST_BYTES_SEC=25.0, _SPORE_FIRST_BYTES_MIN_SEC=5.0,
              _SPORE_CHUNK=16 << 20, spore_readthrough=spore_readthrough,
              log=logging.getLogger('actual-fsh-aba'))
    exec(compile(ast.Module(body=funcs, type_ignores=[]), 'actual-HTTP-route', 'exec'), ns)
    with app.test_client() as client:
        response = client.get('/spore-stream/fsh-key', headers={'Range': 'bytes=0-15'})
        assert response.status_code == 206
        assert response.headers['Content-Range'] == 'bytes 0-15/524288'
        assert response.get_data() == b'A' * 16
    assert ns['_spore_cold_sizes'][metadata.source_key('fsh-key', identity_a)] == 524288
    assert not fs._cache_path('fsh-key').exists()


@pytest.mark.parametrize('damage', ['none', 'missing', 'bytes', 'hash', 'token', 'identity', 'malformed', 'duplicate'])
def test_loaded_fsh_proof_joins_actual_bytes_and_full_identity(world, monkeypatch, damage):
    db, fs, identity = _fsh_fixture(world, monkeypatch)
    with metadata.guarded_release('fsh-key'):
        assert fs.build_and_cache('https://cdn.test/A', 'fsh-key')
    path, proof_path = fs._cache_path('fsh-key'), fs._identity_path('fsh-key')
    proof = json.loads(proof_path.read_bytes())
    if damage == 'missing':
        proof_path.unlink()
    elif damage == 'bytes':
        path.write_bytes(path.read_bytes() + b'changed')
    elif damage in {'hash', 'token', 'identity'}:
        if damage == 'hash':
            proof['sha256'] = '0' * 64
        elif damage == 'token':
            proof['token'] = 'other-key'
        else:
            proof['release_identity'][3] = 'different-provider'
        proof_path.write_text(json.dumps(proof))
    elif damage == 'malformed':
        proof_path.write_text('{')
    elif damage == 'duplicate':
        proof_path.write_text('{"token":"foreign",' + proof_path.read_text()[1:])
    assert (fs.load_bound('fsh-key', identity) is not None) == (damage == 'none')


def test_bound_build_preserves_unproved_legacy_fsh_then_rebuilds(world, monkeypatch):
    import struct
    db, fs, identity = _fsh_fixture(world, monkeypatch)
    path = fs._cache_path('fsh-key')
    legacy = struct.pack('>QQQQ', 0, 0, 999999, 0)
    path.write_bytes(legacy)
    assert fs.load_bound('fsh-key', identity) is None
    with metadata.guarded_release('fsh-key'):
        assert fs.build_and_cache('https://cdn.test/A', 'fsh-key')
    assert fs.load_bound('fsh-key', identity)['cdn_size'] == 524288
    assert [p.read_bytes() for p in (path.parent / '.retired').glob('*/*.fsh')] == [legacy]


def test_release_swap_preserves_and_invalidates_fsh_identity_proof(world, monkeypatch):
    db, fs, identity = _fsh_fixture(world, monkeypatch)
    with metadata.guarded_release('fsh-key'):
        assert fs.build_and_cache('https://cdn.test/A', 'fsh-key')
    proof = fs._identity_path('fsh-key').read_bytes()
    db.update_virtual_item_upgrade('fsh-key', 'B', 'mB', None, None)
    assert not fs._cache_path('fsh-key').exists()
    assert not fs._identity_path('fsh-key').exists()
    assert any(p.read_bytes() == proof for p in
               (Path(config.SPORE_MEDIA_PATH) / '.release-invalidations').glob('*/*.json'))
