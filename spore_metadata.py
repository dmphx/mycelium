"""Serialize release changes and preserve exact-key derived metadata."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import uuid

import config
from io_utils import atomic_write_text

_registry_lock = threading.Lock()
_locks: dict[str, threading.RLock] = {}
_active = threading.local()


def assert_current(token: str) -> None:
    """Recheck every active release binding, including reentrant callbacks."""
    expected = getattr(_active, 'bindings', {}).get(token, ())
    if not expected:
        return
    for value in expected:
        require_identity(token, value)


def require_identity(token: str, expected: tuple) -> None:
    import db
    item = db.get_virtual_item(token)
    if not isinstance(item, dict) or release_identity(item) != expected:
        raise ValueError('Spore release changed during publication')


def source_key(token: str, identity: tuple) -> str:
    import hashlib
    return token + ':' + hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()


def active_identity(token: str) -> tuple | None:
    """Identity earned by the enclosing build, never inferred at publication."""
    assert_current(token)
    bindings = getattr(_active, 'bindings', {}).get(token, ())
    return bindings[0] if bindings else None


def release_identity(item: dict) -> tuple:
    return tuple(item.get(k) for k in
                 ('info_hash', 'file_id', 'protocol', 'debrid_provider', 'rd_id', 'usenet_id'))


def token_lock(token: str) -> threading.RLock:
    if not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', token) is None:
        raise ValueError('unsafe Spore token')
    with _registry_lock:
        return _locks.setdefault(token, threading.RLock())


def _regular(path: Path) -> bool:
    try:
        s = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        raise ValueError('derived metadata is not an owned regular file')
    return True


def invalidate(item: dict) -> list[str]:
    """Preserve this token's old FSH and minfo, then reset derived metadata.

    The caller holds token_lock and an explicit DB transaction. A failure
    prevents the release swap. No media/stub file or other token is removed.
    """
    token = item['token']
    token_lock(token)  # Validate before constructing any path.
    # The URL cache is another release-derived object. Do not import Catbox
    # during a DB-only maintenance process, but invalidate its loaded cache.
    catbox = sys.modules.get('catbox')
    if catbox is not None:
        catbox.invalidate_url_cache(token)
    root = Path(config.SPORE_MEDIA_PATH)
    paths = [root / '.fsh' / (token + '.fsh'),
             root / '.fsh' / (token + '.fsh.identity.json')]
    source = item.get('strm_path')
    if source:
        source = Path(source)
        try:
            relative = source.relative_to(Path(config.MEDIA_PATH))
        except ValueError as exc:
            # Legacy rows can retain a prior absolute MEDIA_PATH. Match only
            # the documented movies/series namespace, never a basename guess.
            anchors = [i for i, part in enumerate(source.parts) if part in {'movies', 'series'}]
            if len(anchors) != 1:
                raise ValueError('cannot prove Spore sidecar ownership') from exc
            relative = Path(*source.parts[anchors[0]:])
        if '..' in relative.parts:
            raise ValueError('unsafe Spore sidecar path')
        paths.append((root / relative).with_suffix('.minfo'))
    present = []
    for path in paths:
        # Refuse symlinked descendants, even when the leaf does not exist.
        for parent in path.parents:
            if parent == root:
                break
            if parent.is_symlink():
                raise ValueError('symlinked metadata parent')
        if _regular(path):
            if path.suffix == '.minfo':
                tokens = [line[6:] for line in path.read_text().splitlines() if line.startswith('token=')]
                if tokens != [token]:
                    raise ValueError('minfo belongs to another or ambiguous token')
            present.append(path)
    if not present:
        return []
    quarantine_root = root / '.release-invalidations'
    if quarantine_root.is_symlink():
        raise ValueError('symlinked metadata quarantine')
    quarantine_root.mkdir(mode=0o700, exist_ok=True)
    quarantine = quarantine_root / (token + '-' + uuid.uuid4().hex)
    quarantine.mkdir(mode=0o700)
    moved = []
    for index, path in enumerate(present):
        target = quarantine / (str(index) + path.suffix)
        if path.suffix == '.minfo':
            # Keep the export's token mapping present. Only old size/codec
            # claims are invalidated; a normal fresh probe can refill them.
            with target.open('xb') as f:
                f.write(path.read_bytes())
                f.flush()
                os.fsync(f.fileno())
            atomic_write_text(path, 'token=' + token + '\nsize=0\n')
        else:
            os.rename(path, target)
        moved.append(str(target))
    with (quarantine / 'manifest.json').open('x') as f:
        json.dump({'token': token, 'source_paths': [str(p) for p in present],
                   'preserved_paths': moved}, f)
        f.flush()
        os.fsync(f.fileno())
    return moved


@contextmanager
def guarded_release(token: str, expected: tuple | None = None):
    """Keep a probe/build from publishing across an in-process release swap."""
    import db
    with token_lock(token):
        item = db.get_virtual_item(token)
        if not isinstance(item, dict) or (expected is not None and release_identity(item) != expected):
            raise ValueError('Spore release changed or is unknown')
        assert_current(token)  # A nested binding cannot hide a stale outer one.
        bindings = getattr(_active, 'bindings', None)
        if bindings is None:
            bindings = _active.bindings = {}
        stack = bindings.setdefault(token, [])
        stack.append(release_identity(item))
        try:
            yield item
            assert_current(token)
        finally:
            stack.pop()
            if not stack:
                del bindings[token]
