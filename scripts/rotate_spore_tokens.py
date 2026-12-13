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
has not seen is reported unavailable. A one-off container cannot see another
container's processes or its port, so the tool does not trust its own probe:
every changing mode needs --app-state FILE, the fresh output of
    docker inspect --format '{{.State.Status}} {{.State.Running}} {{.State.Pid}}' mycelium
(or the word "absent", written only when docker itself answered "No such
object"; see docs/spore-token-rotation.md), and refuses unless it says the
container is not running. It also refuses while anything answers on
the app's port. Run it in a one-off container of the same image with the same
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

The database records each plan (table spore_token_rotations: a random plan id
and its state, never a token). --resume, --rollback and --verify act only on a
plan the database has recorded, and only while the database's tokens agree
with that record. Before any write, every changing mode also checks that the
database exists, that --media-root and --spore-root each exist and each hold
at least one file carrying a token from the plan (the shared staging folder
does not count), and that no sidecar or name would stop the run midway.
A run that would do nothing is refused, not reported clean.

The plan holds the new tokens. Keep DIR private and delete it once the
rotation is accepted.

The running image does not ship /app/scripts, so mount or copy the file in:
    docker run --rm --network none --volumes-from mycelium <image> \\
        python3 /tmp/rotate_spore_tokens.py [--app-state /tmp/app-state \\
            --apply --work-dir /data/ops/token_rotation_<date>]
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
from urllib.parse import quote

TOKEN_RE = re.compile(r"[a-f0-9]{16}")  # spore_server.py accepts nothing else.
STRM_RE = re.compile(r"(?s)(.*/stream/)([A-Za-z0-9_-]{1,128})(\s*)")
TABLES = ("virtual_items", "media_enrichment_queue", "identity_repairs", "plex_playback_events")
FSH_SUFFIXES = (".fsh.identity.json", ".fsh")
STAGING_SUFFIXES = (".media.json", ".media")
TMP_SUFFIX = ".rotate.tmp"
MAX_SMALL_FILE = 64 * 1024
MAX_SIDECAR = 16 * 1024 * 1024
MARKER = "spore_token_rotations"
APP_STATE_MAX_AGE = 600
STOPPED_STATES = ("exited", "created", "dead")
# Counts that mean a pass could not finish its work.
BLOCKING_SUFFIXES = ("_to_rotate", "_sidecar_unrewritable", "_target_exists")
_KNOWN_TOKENS: set = set()


class Refused(Exception):
    """The rotation cannot proceed safely; nothing further is changed."""


def mask(token) -> str:
    return (str(token)[:4] + "…") if token else "(none)"


def redact(text: str) -> str:
    """No message may carry a whole token: file names under .fsh and staging are tokens."""
    text = re.sub(r"[A-Za-z0-9_-]{4,128}", lambda m: mask(m.group(0)) if m.group(0) in _KNOWN_TOKENS else m.group(0),
                  str(text))
    return re.sub(r"[a-f0-9]{16,}", lambda m: m.group(0)[:4] + "…", text)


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


def _sidecar(path: Path, old: str, new: str) -> tuple[str, bytes | None]:
    """Judge a JSON sidecar without ever raising: 'done', 'pending' (with the new bytes),
    'foreign' (readable, and not naming this token) or 'unrewritable' (unreadable, too
    large, or not rewritable exactly).

    A pending rewrite changes only the token value, so every other byte stays as written.
    """
    try:
        data = path.read_bytes() if _regular(path) and os.lstat(path).st_size <= MAX_SIDECAR else None
    except OSError:
        data = None
    if data is None:
        # It may well name the old token; unread, it cannot be called done or foreign.
        return "unrewritable", None
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict) or value.get("token") not in (old, new):
        return "foreign", None
    if value["token"] == new:
        return "done", None
    pattern = re.compile(rb'("token"\s*:\s*")' + re.escape(old.encode()) + rb'"')
    changed, hits = pattern.subn(rb"\g<1>" + new.encode() + b'"', data)
    try:
        exact = hits == 1 and json.loads(changed) == {**value, "token": new}
    except (ValueError, RecursionError):
        exact = False
    return ("pending", changed) if exact else ("unrewritable", None)


def rotate_named(folder: Path, suffixes: tuple, label: str, mapping: dict, write: bool, counts: Counts) -> None:
    """Rename <old><suffix> to <new><suffix>; a JSON sidecar also carries the token inside.

    The name moves first and the content second. A run that stops between the
    two leaves a file named for the new token that still names the old one
    inside; the second half below finishes it, in either direction.

    Nothing here raises for what a file holds. A sidecar that does not name its
    own token was already unusable to the application; it keeps its bytes and
    follows its name. A name already taken, or a sidecar that cannot be
    rewritten exactly, is counted and left: the dry run shows it, --apply
    refuses it before anything is written, and --verify reports it.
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
        path = folder / name
        if stem in mapping:
            old, new = stem, mapping[stem]
            target = folder / (new + suffix)
            if not _regular(path):
                counts.add(label + "_not_regular")
                continue
            if os.path.lexists(target):
                counts.add(label + "_target_exists")
                continue
            counts.add(label + "_to_rotate")
            if write:
                os.rename(path, target)
                changed = True
                counts.add(label + "_rotated")
                path = target
        elif stem in origin:
            old, new = origin[stem], stem
            if not _regular(path):
                continue
            counts.add(label + "_already_new")
        else:
            continue
        if not suffix.endswith(".json"):
            continue
        verdict, data = _sidecar(path, old, new)
        if verdict == "pending":
            counts.add(label + "_content_to_rotate")
            if write:
                _replace_file(path, data, keep_mtime=True)
                changed = True
        elif verdict != "done":
            counts.add(f"{label}_sidecar_{verdict}")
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


def _open_db(db_path: Path, write: bool):
    """Open the database that is there. SQLite must never create one for a mistyped path."""
    if not _regular(db_path):
        raise Refused("--db is not an existing database file")
    mode = "rw" if write else "ro"
    return sqlite3.connect(f"file:{quote(str(db_path))}?mode={mode}", uri=True, timeout=60, isolation_level=None)


def rotate_db(db_path: Path, pairs: list, write: bool, counts: Counts, mark: tuple | None = None) -> None:
    """Move the tokens in one transaction; `mark` (plan id, state) records the outcome in the same one."""
    conn = _open_db(db_path, write)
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
            marked = 1
            if mark:
                marked = conn.execute(f"UPDATE {MARKER} SET state=?, finished_at=? WHERE plan_id=?",
                                      (mark[1], _now(), mark[0])).rowcount
            if left or distinct != total or marked != 1:
                conn.execute("ROLLBACK")
                raise Refused("the database update did not come out clean; it was rolled back")
            conn.execute("COMMIT")
    finally:
        conn.close()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def recorded_state(db_path: Path, plan_id: str, pairs: list) -> tuple[str | None, str, int]:
    """What the database says about this plan: its recorded state, which side of the plan
    virtual_items holds ('old' or 'new'), and how many other rotations are unfinished.

    `pairs` is the plan as saved, old to new. A plan whose items are not all on one side
    does not belong to this database, or the database changed under it.
    """
    conn = _open_db(db_path, write=False)
    try:
        _tables(conn)
        _load_pairs(conn, pairs)
        state, unfinished = None, 0
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (MARKER,)).fetchone():
            row = conn.execute(f"SELECT state FROM {MARKER} WHERE plan_id=?", (plan_id,)).fetchone()
            state = row[0] if row else None
            unfinished = conn.execute(
                f"SELECT COUNT(*) FROM {MARKER} WHERE state='started' AND plan_id<>?", (plan_id,)).fetchone()[0]
        olds = conn.execute("SELECT COUNT(*) FROM virtual_items WHERE token IN (SELECT old FROM rotation)").fetchone()[0]
        news = conn.execute("SELECT COUNT(*) FROM virtual_items WHERE token IN (SELECT new FROM rotation)").fetchone()[0]
    finally:
        conn.close()
    if olds == len(pairs) and not news:
        return state, "old", unfinished
    if news == len(pairs) and not olds:
        return state, "new", unfinished
    raise Refused(f"the plan does not match this database: of its {len(pairs)} items, "
                  f"{olds} hold the old token and {news} the new one")


def record_start(db_path: Path, plan_id: str, items: int) -> None:
    conn = _open_db(db_path, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"CREATE TABLE IF NOT EXISTS {MARKER} (plan_id TEXT PRIMARY KEY, items INTEGER NOT NULL, "
                     "state TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT)")
        if conn.execute(f"SELECT COUNT(*) FROM {MARKER} WHERE state='started'").fetchone()[0]:
            conn.execute("ROLLBACK")
            raise Refused("the database records a rotation that was started and not finished; "
                          "--resume or --rollback that one first")
        conn.execute(f"INSERT INTO {MARKER}(plan_id, items, state, started_at) VALUES (?, ?, 'started', ?)",
                     (plan_id, items, _now()))
        conn.execute("COMMIT")
    finally:
        conn.close()


def current_tokens(db_path: Path) -> list:
    conn = _open_db(db_path, write=False)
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


def require_app_stopped(args) -> None:
    """Refuse unless the app is shown to be down. The port probe alone proves nothing from a
    container with its own network, so the operator's fresh docker state is required as well."""
    if app_is_running(args.port):
        raise Refused(f"Mycelium answers on port {args.port}; stop it first")
    how = ("give --app-state FILE holding the fresh output of: docker inspect --format "
           "'{{.State.Status}} {{.State.Running}} {{.State.Pid}}' mycelium (or the word absent)")
    if args.app_state is None:
        raise Refused("cannot prove Mycelium is stopped; " + how)
    if not _regular(args.app_state):
        raise Refused("--app-state is not a regular file; " + how)
    age = time.time() - os.lstat(args.app_state).st_mtime
    if not -5 <= age <= APP_STATE_MAX_AGE:
        raise Refused(f"--app-state was not written in the last {APP_STATE_MAX_AGE // 60} minutes; read the state again")
    words = (_read_small(args.app_state) or b"").decode("utf-8", "replace").split()
    if words != ["absent"] and not (len(words) == 3 and words[0] in STOPPED_STATES and words[1:] == ["false", "0"]):
        raise Refused("--app-state does not say the container is stopped; stop Mycelium first")


def run_files(args, pairs: list, write: bool) -> Counts:
    mapping = dict(pairs)
    done = set(mapping.values())
    counts = Counts(items=len(pairs))
    rotate_strms(args.media_root, mapping, done, write, counts)
    rotate_minfos(args.spore_root, mapping, done, write, counts)
    rotate_named(args.spore_root / ".fsh", FSH_SUFFIXES, "fsh", mapping, write, counts)
    rotate_named(args.staging_root, STAGING_SUFFIXES, "staging", mapping, write, counts)
    return counts


def run(args, pairs: list, write: bool, mark: tuple | None = None) -> Counts:
    counts = run_files(args, pairs, write)
    rotate_db(args.db, pairs, write, counts, mark)
    return counts


ROOT_COUNTERS = {
    "--media-root": ("strm_to_rotate", "strm_already_new"),
    "--spore-root": ("minfo_to_rotate", "minfo_already_new", "fsh_to_rotate", "fsh_already_new"),
}


def roots_not_carrying_the_plan(args, counts: dict) -> list:
    """The library roots that are missing, or hold no file carrying a token from the plan.

    Each root is judged on its own files. The staging folder is shared by every pool
    and proves nothing about where --media-root and --spore-root point.
    """
    bad = []
    for name, root in (("--media-root", args.media_root), ("--spore-root", args.spore_root)):
        if not root.is_dir():
            bad.append(f"{name} is not an existing folder")
        elif not sum(counts.get(key, 0) for key in ROOT_COUNTERS[name]):
            bad.append(f"{name} holds no file carrying a token from this plan")
    return bad


def blocking(counts: dict) -> dict:
    return {key: value for key, value in counts.items() if value and key.endswith(BLOCKING_SUFFIXES)}


def preflight(args, pairs: list, fresh: bool) -> None:
    """Read-only checks that must all pass before the first write of any changing mode."""
    scan = run_files(args, pairs, write=False)
    bad = roots_not_carrying_the_plan(args, scan)
    if bad:
        raise Refused("; ".join(bad) + ". Nothing was changed")
    stoppers = {key: value for key, value in scan.items()
                if value and key.endswith(("_sidecar_unrewritable", "_target_exists"))}
    if fresh and stoppers:
        raise Refused("the run would stop midway: "
                      + ", ".join(f"{key}={value}" for key, value in sorted(stoppers.items())))


def verify(args, pairs: list, plan_id: str | None = None, plan_pairs: list | None = None) -> Counts:
    """Read-only: nothing may still carry an old token, every item's .strm must name its row's
    token, the folders must hold the plan's files, and the database must record the plan as applied."""
    leftover = run(args, pairs, write=False)
    problems = Counts(blocking(leftover))
    for name in ROOT_COUNTERS:
        if any(line.startswith(name) for line in roots_not_carrying_the_plan(args, leftover)):
            problems.add("verify_" + name.strip("-").replace("-", "_") + "_missing_or_without_plan_files")
    if plan_id is not None:
        try:
            state, side, _ = recorded_state(args.db, plan_id, plan_pairs)
        except Refused:
            state, side = None, None
        if (state, side) != ("rotated", "new"):
            problems.add("verify_database_does_not_record_this_plan_as_applied")
    conn = _open_db(args.db, write=False)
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


def _load_plan(work: Path) -> tuple[str, list]:
    path = _plan_path(work)
    if path.is_symlink() or not path.is_file():
        raise Refused(f"no plan in {work}")
    if stat.S_IMODE(os.lstat(path).st_mode) & 0o077:
        raise Refused("the plan is readable by others; fix its mode before using it")
    try:
        plan = json.loads(path.read_text())
        plan_id, pairs = plan["id"], plan["pairs"]
        good = (isinstance(plan_id, str) and re.fullmatch(r"[a-f0-9]{32}", plan_id) and pairs
                and all(len(p) == 2 and isinstance(p[0], str) and TOKEN_RE.fullmatch(p[1]) for p in pairs)
                and len({p[0] for p in pairs}) == len({p[1] for p in pairs}) == len(pairs))
    except (ValueError, KeyError, TypeError):
        good = False
    if not good:
        raise Refused("the plan is not a token rotation plan")
    for old, new in pairs:
        _KNOWN_TOKENS.update((old, new))
    return plan_id, pairs


def _save_plan(work: Path, plan_id: str, pairs: list) -> None:
    os.mkdir(work, 0o700)
    fd = os.open(_plan_path(work), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"version": 2, "id": plan_id, "created": _now(), "pairs": pairs}, handle)
        handle.flush()
        os.fsync(handle.fileno())


def _snapshot_db(db_path: Path, work: Path) -> None:
    target = work / "requests-before-rotation.db"
    source = _open_db(db_path, write=False)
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


def _finish(args, pairs: list, title: str, plan_id: str, plan_pairs: list, state: str) -> int:
    _report(title, run(args, pairs, write=True, mark=(plan_id, state)))
    if state == "rolled_back":
        checked = verify(args, pairs)
    else:
        checked = verify(args, pairs, plan_id, plan_pairs)
    problems = checked.pop("problems")
    _report("verify", {key: value for key, value in checked.items() if key.startswith("verify_") or key == "items"})
    if problems:
        _report("NOT CLEAN", problems)
        return 1
    print("clean: no old token is left in the database or on disk")
    return 0


# What the database must record, and hold, for each mode to act on a saved plan.
ALLOWED = {
    "resume": {("started", "old"), ("rotated", "new")},
    "rollback": {("started", "old"), ("rotated", "new"), ("rolled_back", "old")},
}


def _bound_plan(args, work: Path, mode: str) -> tuple[str, list]:
    plan_id, pairs = _load_plan(work)
    state, side, _ = recorded_state(args.db, plan_id, pairs)
    if state is None:
        raise Refused("this database has no record of that plan. If its --apply stopped before "
                      "recording it, nothing was changed: remove the folder and run --apply again")
    if (state, side) not in ALLOWED[mode]:
        raise Refused(f"the database records this plan as {state} while holding its {side} tokens; "
                      f"--{mode} does not apply")
    return plan_id, pairs


def _main(ap, args) -> int:
    if args.verify:
        plan_id, pairs = _load_plan(args.verify)
        checked = verify(args, pairs, plan_id, pairs)
        problems = checked.pop("problems")
        _report("verify", checked)
        if problems:
            _report("NOT CLEAN", problems)
        return 1 if problems else 0
    if args.apply and not args.work_dir:
        ap.error("--apply needs --work-dir")
    if not _regular(args.db):
        raise Refused("--db is not an existing database file")
    if args.apply or args.resume or args.rollback:
        require_app_stopped(args)
    if args.resume:
        plan_id, pairs = _bound_plan(args, args.resume, "resume")
        preflight(args, pairs, fresh=False)
        return _finish(args, pairs, "resumed", plan_id, pairs, "rotated")
    if args.rollback:
        plan_id, pairs = _bound_plan(args, args.rollback, "rollback")
        back = [[new, old] for old, new in pairs]
        preflight(args, back, fresh=False)
        return _finish(args, back, "rolled back", plan_id, pairs, "rolled_back")
    existing = current_tokens(args.db)
    _KNOWN_TOKENS.update(str(token) for token in existing)
    _KNOWN_TOKENS.update(args.token)
    if len(set(existing)) != len(existing):
        raise Refused("virtual_items holds duplicate tokens")
    unknown = [t for t in args.token if t not in set(existing)]
    if unknown:
        raise Refused(f"{len(unknown)} of the named tokens are not in the database: "
                      + ", ".join(mask(t) for t in unknown))
    chosen = list(dict.fromkeys(args.token)) or existing
    if not chosen:
        raise Refused("the database holds no token to rotate")
    pairs = mint(existing, chosen)
    _KNOWN_TOKENS.update(new for _, new in pairs)
    if not args.apply:
        counts = run(args, pairs, write=False)
        counts["tokens_not_16_hex"] = sum(1 for t in chosen if not TOKEN_RE.fullmatch(t))
        _report("dry run: nothing changed, no token minted for keeping", counts)
        stoppers = blocking({k: v for k, v in counts.items() if not k.endswith("_to_rotate")})
        if stoppers:
            _report("--apply would refuse", stoppers)
        return 0
    if os.path.lexists(args.work_dir):
        raise Refused(f"{args.work_dir} exists; use --resume to finish it")
    plan_id = secrets.token_hex(16)
    if recorded_state(args.db, plan_id, pairs)[2]:
        raise Refused("the database records a rotation that was started and not finished; "
                      "--resume or --rollback that one first")
    preflight(args, pairs, fresh=True)
    _save_plan(args.work_dir, plan_id, pairs)
    if not args.no_db_copy:
        _snapshot_db(args.db, args.work_dir)
    record_start(args.db, plan_id, len(pairs))
    return _finish(args, pairs, "rotated", plan_id, pairs, "rotated")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("DB_PATH", "/data/requests.db")))
    ap.add_argument("--media-root", type=Path, default=Path(os.environ.get("MEDIA_PATH", "/data/media")))
    ap.add_argument("--spore-root", type=Path, default=Path(os.environ.get("SPORE_MEDIA_PATH", "/data/plex-media")))
    ap.add_argument("--staging-root", type=Path,
                    default=Path(os.environ.get("ENRICHMENT_CACHE_DIR", "/mnt/spore-cache/analysis")))
    ap.add_argument("--port", type=int, default=int(os.environ.get("LISTEN_PORT", "8088")),
                    help="Mycelium's port; a rotation is refused while it answers")
    ap.add_argument("--app-state", type=Path, metavar="FILE",
                    help="fresh `docker inspect` state of the Mycelium container, or the word absent; "
                         "needed by every changing mode")
    ap.add_argument("--token", action="append", default=[], help="rotate only this token (repeatable)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--resume", type=Path, metavar="DIR")
    mode.add_argument("--verify", type=Path, metavar="DIR")
    mode.add_argument("--rollback", type=Path, metavar="DIR")
    ap.add_argument("--work-dir", type=Path)
    ap.add_argument("--no-db-copy", action="store_true", help="skip the database copy (you already hold one)")
    args = ap.parse_args(argv)
    _KNOWN_TOKENS.clear()
    try:
        return _main(ap, args)
    except Refused as error:
        print(f"REFUSED: {redact(error)}", file=sys.stderr)
    except Exception as error:  # noqa: BLE001 - a traceback or raw message could print a whole token
        print(f"STOPPED: {type(error).__name__}: {redact(error)}", file=sys.stderr)
        print("Nothing is half-written inside a file. Fix the cause, then --resume or --rollback the same "
              "folder.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
