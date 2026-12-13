"""
Replace Spore stream tokens with new ones everywhere they are stored.

A Spore token is a bearer capability: /stream/<token> and /spore-stream/<token>
serve the media with no login. When tokens have been disclosed, the only repair
is to mint new ones. This tool does that for every virtual item, or for the
ones named with --token, and it can be run again whenever tokens leak.

What moves, all keyed on the old token:
  database   virtual_items.token, media_enrichment_queue.token,
             identity_repairs.token, plex_playback_events.token
  .strm      every file under --media-root whose content ends /stream/<token>
  .minfo     every file under --spore-root with a token=<token> line
  fast-start <token>.fsh and <token>.fsh.identity.json under <spore-root>/.fsh
  staging    <token>.media and <token>.media.json under --staging-root

What does not move: file names, folders and library paths. Plex, Jellyfin and
the Spore NFS server identify an item by its path, so library identity and
watch state stay where they are. The read-through block cache is keyed on the
token, so it starts cold; its old blocks age out on the cache budget. Old
database backups still hold the old tokens: restoring one brings them back.

Mycelium must be stopped. Its running process keeps token-keyed state in
memory (availability, CDN links, open files), and an item whose new token it
has not seen is reported unavailable. The tool refuses while the app answers
on its port. Run it in a one-off container of the same image with the same
mounts, then start Mycelium, check Plex's view of the NFS tree, and scan
Jellyfin so it reads the new .strm contents.

Dry run by default: it reads everything, changes nothing, and prints counts.
Tokens are never printed in full.

  --apply --work-dir DIR   mint, save the plan in DIR (0600), copy the database
                           there, rotate, verify. DIR must not exist yet.
  --resume DIR             finish an interrupted --apply from its saved plan.
                           Every step accepts work already done.
  --verify DIR             read-only check that DIR's plan is fully applied.
  --rollback DIR           put the old tokens back from DIR's plan.

The plan holds the new tokens. Keep DIR private and delete it once the
rotation is accepted.

The running image does not ship /app/scripts, so mount or copy the file in:
    docker run --rm --network none --volumes-from mycelium <image> \\
        python3 /tmp/rotate_spore_tokens.py [--apply --work-dir /data/ops/token_rotation_<date>]
"""
import argparse
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import sys
import time
from pathlib import Path

TOKEN_RE = re.compile(r"[a-f0-9]{16}")  # spore_server.py accepts nothing else.
STRM_RE = re.compile(r"(?s)(.*/stream/)([A-Za-z0-9_-]{1,128})(\s*)")
TABLES = ("virtual_items", "media_enrichment_queue", "identity_repairs", "plex_playback_events")
FSH_SUFFIXES = (".fsh.identity.json", ".fsh")
STAGING_SUFFIXES = (".media.json", ".media")
TMP_SUFFIX = ".rotate.tmp"
MAX_SMALL_FILE = 64 * 1024


class Refused(Exception):
    """The rotation cannot proceed safely; nothing further is changed."""


def mask(token) -> str:
    return (str(token)[:4] + "…") if token else "(none)"


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _replace_file(path: Path, data: bytes, keep_mtime: bool) -> None:
    """Swap in new content atomically, keeping mode and owner."""
    before = os.lstat(path)
    tmp = path.with_name("." + path.name + TMP_SUFFIX)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, stat.S_IMODE(before.st_mode))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), stat.S_IMODE(before.st_mode))
            try:
                os.fchown(handle.fileno(), before.st_uid, before.st_gid)
            except PermissionError:
                pass
            os.fsync(handle.fileno())
        if keep_mtime:
            os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _sync_folder(folder: Path) -> None:
    """Make renames in this folder durable. A whole-machine sync would stall behind unrelated writers."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _walk(root: Path, suffix: str):
    if not root.is_dir():
        return
    for folder, dirs, files in os.walk(root, followlinks=False):
        # Hidden folders hold retired and quarantined history, never a live copy.
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.endswith(suffix) and not name.endswith(TMP_SUFFIX):
                yield Path(folder) / name


def _read_small(path: Path) -> bytes | None:
    if not _regular(path) or os.lstat(path).st_size > MAX_SMALL_FILE:
        return None
    return path.read_bytes()


class Counts(dict):
    def add(self, key: str, n: int = 1) -> None:
        self[key] = self.get(key, 0) + n


def strm_token(data: bytes) -> tuple[str, str, str] | None:
    try:
        match = STRM_RE.fullmatch(data.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    return match.groups() if match else None


def rotate_strms(root: Path, mapping: dict, done: set, write: bool, counts: Counts) -> None:
    for path in _walk(root, ".strm"):
        data = _read_small(path)
        parts = strm_token(data) if data is not None else None
        if parts is None:
            counts.add("strm_unreadable")
            continue
        prefix, token, tail = parts
        if token in mapping:
            counts.add("strm_to_rotate")
            if write:
                _replace_file(path, (prefix + mapping[token] + tail).encode("utf-8"), keep_mtime=False)
                counts.add("strm_rotated")
        elif token in done:
            counts.add("strm_already_new")
        else:
            counts.add("strm_other_token")


def rotate_minfos(root: Path, mapping: dict, done: set, write: bool, counts: Counts) -> None:
    for path in _walk(root, ".minfo"):
        data = _read_small(path)
        if data is None:
            counts.add("minfo_unreadable")
            continue
        lines = data.split(b"\n")
        hits = 0
        for index, line in enumerate(lines):
            if not line.startswith(b"token="):
                continue
            token = line[6:].decode("utf-8", "replace")
            if token in mapping:
                lines[index] = b"token=" + mapping[token].encode()
                hits += 1
            elif token in done:
                counts.add("minfo_already_new")
            else:
                counts.add("minfo_other_token")
        if hits:
            counts.add("minfo_to_rotate")
            if write:
                # Same length and same mtime: only the token line differs for readers.
                _replace_file(path, b"\n".join(lines), keep_mtime=True)
                counts.add("minfo_rotated")


def _rewrite_json_token(path: Path, old: str, new: str) -> bytes:
    """Change only the token value, so every other byte of the sidecar stays as written."""
    data = path.read_bytes()
    value = json.loads(data)
    if not isinstance(value, dict) or value.get("token") not in (old, new):
        raise Refused(f"{path.name[:4]}… sidecar names another token")
    if value["token"] == new:
        return data
    pattern = re.compile(rb'("token"\s*:\s*")' + re.escape(old.encode()) + rb'"')
    changed, hits = pattern.subn(rb"\g<1>" + new.encode() + b'"', data)
    if hits != 1 or json.loads(changed) != {**value, "token": new}:
        raise Refused(f"{path.name[:4]}… sidecar could not be rewritten exactly")
    return changed


def rotate_named(folder: Path, suffixes: tuple, label: str, mapping: dict, write: bool, counts: Counts) -> None:
    """Rename <old><suffix> to <new><suffix>; a JSON sidecar also carries the token inside.

    The name moves first and the content second. A run that stops between the
    two leaves a file named for the new token that still names the old one
    inside; the second half below finishes it, in either direction.
    """
    if not folder.is_dir() or folder.is_symlink():
        return
    origin = {new: old for old, new in mapping.items()}
    changed = False
    for name in sorted(os.listdir(folder)):
        suffix = next((s for s in suffixes if name.endswith(s)), None)
        if suffix is None:
            continue
        stem = name[: -len(suffix)]
        if stem in mapping:
            source, target = folder / name, folder / (mapping[stem] + suffix)
            if not _regular(source):
                counts.add(label + "_not_regular")
                continue
            counts.add(label + "_to_rotate")
            if not write:
                continue
            if target.exists():
                raise Refused(f"{label}: a file for the new token {mask(mapping[stem])} already exists")
            os.rename(source, target)
            changed = True
            counts.add(label + "_rotated")
            stem, name = mapping[stem], target.name
        if stem in origin and suffix.endswith(".json"):
            path = folder / name
            if not _regular(path):
                continue
            data = _rewrite_json_token(path, origin[stem], stem)
            if data != path.read_bytes():
                counts.add(label + "_content_to_rotate")
                if write:
                    _replace_file(path, data, keep_mtime=True)
                    changed = True
    if changed:
        _sync_folder(folder)


def _tables(conn) -> list:
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "virtual_items" not in present:
        raise Refused("the database has no virtual_items table")
    return [table for table in TABLES if table in present]


def _load_pairs(conn, pairs) -> None:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS rotation(old TEXT PRIMARY KEY, new TEXT NOT NULL UNIQUE)")
    conn.execute("DELETE FROM rotation")
    conn.executemany("INSERT INTO rotation(old, new) VALUES (?, ?)", pairs)


def rotate_db(db_path: Path, pairs: list, write: bool, counts: Counts) -> None:
    conn = sqlite3.connect(db_path if write else f"file:{db_path}?mode=ro", uri=not write, timeout=60,
                           isolation_level=None)
    try:
        _load_pairs(conn, pairs)
        tables = _tables(conn)
        if write:
            conn.execute("BEGIN IMMEDIATE")
        for table in tables:
            waiting = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE token IN (SELECT old FROM rotation)").fetchone()[0]
            counts.add(f"db_{table}_to_rotate", waiting)
            if write and waiting:
                conn.execute(f"UPDATE {table} SET token=(SELECT new FROM rotation WHERE old={table}.token) "
                             f"WHERE token IN (SELECT old FROM rotation)")
        if write:
            left = sum(conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE token IN (SELECT old FROM rotation)").fetchone()[0]
                for table in tables)
            distinct, total = conn.execute("SELECT COUNT(DISTINCT token), COUNT(*) FROM virtual_items").fetchone()
            if left or distinct != total:
                conn.execute("ROLLBACK")
                raise Refused("the database update did not come out clean; it was rolled back")
            conn.execute("COMMIT")
    finally:
        conn.close()


def current_tokens(db_path: Path) -> list:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
    try:
        _tables(conn)
        return [row[0] for row in conn.execute("SELECT token FROM virtual_items ORDER BY id")]
    finally:
        conn.close()


def mint(existing: list, chosen: list) -> list:
    taken = set(existing)
    pairs = []
    for old in chosen:
        new = secrets.token_hex(8)
        while new in taken:
            new = secrets.token_hex(8)
        taken.add(new)
        pairs.append([old, new])
    return pairs


def app_is_running(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def run(args, pairs: list, write: bool) -> Counts:
    mapping = dict(pairs)
    done = set(mapping.values())
    counts = Counts(items=len(pairs))
    rotate_strms(args.media_root, mapping, done, write, counts)
    rotate_minfos(args.spore_root, mapping, done, write, counts)
    rotate_named(args.spore_root / ".fsh", FSH_SUFFIXES, "fsh", mapping, write, counts)
    rotate_named(args.staging_root, STAGING_SUFFIXES, "staging", mapping, write, counts)
    rotate_db(args.db, pairs, write, counts)
    return counts


def verify(args, pairs: list) -> Counts:
    """Read-only: nothing may still carry an old token, and every item's .strm must name its row's token."""
    leftover = run(args, pairs, write=False)
    problems = Counts({key: value for key, value in leftover.items() if key.endswith("_to_rotate") and value})
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=60)
    try:
        rows = conn.execute("SELECT token, strm_path FROM virtual_items WHERE strm_path IS NOT NULL").fetchall()
    finally:
        conn.close()
    new_tokens = set(dict(pairs).values())
    for token, strm_path in rows:
        if token not in new_tokens:
            continue
        path = Path(strm_path)
        data = _read_small(path) if path.is_absolute() else None
        parts = strm_token(data) if data is not None else None
        if not path.is_absolute() or not os.path.lexists(path):
            # Many rows never had a .strm, and one pool holds only part of the library,
            # so absence is reported for comparison with the dry run, not judged here.
            leftover.add("verify_rows_without_strm")
        elif parts is None:
            problems.add("verify_strm_unreadable")
        elif parts[1] != token:
            problems.add("verify_strm_disagrees_with_row")
    leftover["problems"] = dict(problems)
    return leftover


def _report(title: str, counts: dict) -> None:
    print(title)
    for key in sorted(counts):
        print(f"  {key}: {counts[key]}")


def _plan_path(work: Path) -> Path:
    return work / "plan.json"


def _load_plan(work: Path) -> list:
    path = _plan_path(work)
    if path.is_symlink() or not path.is_file():
        raise Refused(f"no plan in {work}")
    if stat.S_IMODE(os.lstat(path).st_mode) & 0o077:
        raise Refused("the plan is readable by others; fix its mode before using it")
    pairs = json.loads(path.read_text())["pairs"]
    if not pairs or any(len(p) != 2 or not TOKEN_RE.fullmatch(p[1]) for p in pairs):
        raise Refused("the plan is not a token rotation plan")
    return pairs


def _save_plan(work: Path, pairs: list) -> None:
    os.mkdir(work, 0o700)
    fd = os.open(_plan_path(work), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"version": 1, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "pairs": pairs}, handle)
        handle.flush()
        os.fsync(handle.fileno())


def _snapshot_db(db_path: Path, work: Path) -> None:
    target = work / "requests-before-rotation.db"
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=60)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise Refused("the database copy failed its integrity check")
    finally:
        copy.close()
        source.close()


def _finish(args, pairs: list, title: str) -> int:
    _report(title, run(args, pairs, write=True))
    checked = verify(args, pairs)
    problems = checked.pop("problems")
    _report("verify", {key: value for key, value in checked.items() if key.startswith("verify_") or key == "items"})
    if problems:
        _report("NOT CLEAN", problems)
        return 1
    print("clean: no old token is left in the database or on disk")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("DB_PATH", "/data/requests.db")))
    ap.add_argument("--media-root", type=Path, default=Path(os.environ.get("MEDIA_PATH", "/data/media")))
    ap.add_argument("--spore-root", type=Path, default=Path(os.environ.get("SPORE_MEDIA_PATH", "/data/plex-media")))
    ap.add_argument("--staging-root", type=Path,
                    default=Path(os.environ.get("ENRICHMENT_CACHE_DIR", "/mnt/spore-cache/analysis")))
    ap.add_argument("--port", type=int, default=int(os.environ.get("LISTEN_PORT", "8088")),
                    help="Mycelium's port; a rotation is refused while it answers")
    ap.add_argument("--token", action="append", default=[], help="rotate only this token (repeatable)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--resume", type=Path, metavar="DIR")
    mode.add_argument("--verify", type=Path, metavar="DIR")
    mode.add_argument("--rollback", type=Path, metavar="DIR")
    ap.add_argument("--work-dir", type=Path)
    ap.add_argument("--no-db-copy", action="store_true", help="skip the database copy (you already hold one)")
    args = ap.parse_args(argv)
    try:
        if args.verify:
            checked = verify(args, _load_plan(args.verify))
            problems = checked.pop("problems")
            _report("verify", checked)
            if problems:
                _report("NOT CLEAN", problems)
            return 1 if problems else 0
        changing = args.apply or args.resume or args.rollback
        if changing and app_is_running(args.port):
            raise Refused(f"Mycelium answers on port {args.port}; stop it first")
        if args.resume:
            return _finish(args, _load_plan(args.resume), "resumed")
        if args.rollback:
            pairs = [[new, old] for old, new in _load_plan(args.rollback)]
            return _finish(args, pairs, "rolled back")
        existing = current_tokens(args.db)
        if len(set(existing)) != len(existing):
            raise Refused("virtual_items holds duplicate tokens")
        unknown = [t for t in args.token if t not in set(existing)]
        if unknown:
            raise Refused(f"{len(unknown)} of the named tokens are not in the database: "
                          + ", ".join(mask(t) for t in unknown))
        chosen = list(dict.fromkeys(args.token)) or existing
        pairs = mint(existing, chosen)
        if not args.apply:
            counts = run(args, pairs, write=False)
            counts["tokens_not_16_hex"] = sum(1 for t in chosen if not TOKEN_RE.fullmatch(t))
            _report("dry run: nothing changed, no token minted for keeping", counts)
            return 0
        if not args.work_dir:
            ap.error("--apply needs --work-dir")
        if args.work_dir.exists():
            raise Refused(f"{args.work_dir} exists; use --resume to finish it")
        _save_plan(args.work_dir, pairs)
        if not args.no_db_copy:
            _snapshot_db(args.db, args.work_dir)
        return _finish(args, pairs, "rotated")
    except Refused as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
