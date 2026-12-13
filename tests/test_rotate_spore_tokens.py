"""scripts/rotate_spore_tokens.py: every stored copy of a token moves, nothing else does."""
import hashlib
import importlib.util
import json
import os
import socket
import sqlite3
import stat
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("rotate_spore_tokens_tool", _ROOT / "scripts" / "rotate_spore_tokens.py")
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

A, B, C = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc"
ORPHAN = "dddddddddddddddd"
HOST = "https://mycelium.example/stream/"


class Library:
    def __init__(self, root: Path):
        self.root = root
        self.media, self.spore, self.staging = root / "media", root / "plex-media", root / "analysis"
        self.db = root / "requests.db"
        self.work = root / "ops" / "rotation"
        (root / "ops").mkdir()
        # What the operator's `docker inspect` printed for the stopped container.
        self.app_state = root / "ops" / "app-state"
        self.app_state.write_text("exited false 0\n")
        for folder in (self.media / "tv/Show/Season 01", self.media / "movies/Film (2020)",
                       self.spore / "tv/Show/Season 01", self.spore / "movies/Film (2020)",
                       self.spore / ".fsh", self.staging):
            folder.mkdir(parents=True)
        self.strm = {A: self.media / "tv/Show/Season 01/Show S01E01.strm",
                     B: self.media / "tv/Show/Season 01/Show S01E02.strm",
                     C: self.media / "movies/Film (2020)/Film (2020).strm"}
        for token, path in self.strm.items():
            path.write_text(HOST + token)
        # A second .strm for the same item, and one whose token no row owns.
        self.duplicate = self.media / "tv/Show/Season 01/Show S01E01 copy.strm"
        self.duplicate.write_text(HOST + A)
        self.orphan = self.media / "movies/Film (2020)/Old.strm"
        self.orphan.write_text(HOST + ORPHAN)
        self.minfo = {A: self.spore / "tv/Show/Season 01/Show S01E01.minfo",
                      C: self.spore / "movies/Film (2020)/Film (2020).minfo"}
        self.minfo[A].write_text(f"token={A}\nsize=123\ncdn_video_codec=hevc\n")
        self.minfo[C].write_text(f"token={C}\nsize=0\n")
        os.utime(self.minfo[A], ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        self.fsh_bytes = b"FSH\x00" + b"x" * 60
        (self.spore / ".fsh" / f"{A}.fsh").write_bytes(self.fsh_bytes)
        (self.spore / ".fsh" / f"{A}.fsh.identity.json").write_text(json.dumps({
            "version": 1, "token": A, "release_identity": ["h", 1, None, None, None, "torrent"],
            "sha256": hashlib.sha256(self.fsh_bytes).hexdigest()}, separators=(",", ":")))
        (self.spore / ".fsh" / f"{C}.fsh").write_bytes(b"unbound")
        (self.staging / f"{B}.media").write_bytes(b"media")
        (self.staging / f"{B}.media.json").write_text(json.dumps({"token": B, "size": 5}))
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            CREATE TABLE virtual_items (id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, strm_path TEXT, title TEXT);
            CREATE TABLE media_enrichment_queue (token TEXT PRIMARY KEY, state TEXT);
            CREATE TABLE identity_repairs (id INTEGER PRIMARY KEY, token TEXT NOT NULL);
            CREATE TABLE plex_playback_events (event_id TEXT PRIMARY KEY, token TEXT);
            -- Stands in for a media server's watch state, which is keyed on the library path.
            CREATE TABLE watch_state (strm_path TEXT PRIMARY KEY, played INTEGER, position INTEGER);
        """)
        for index, token in enumerate((A, B, C), 1):
            conn.execute("INSERT INTO virtual_items VALUES (?,?,?,?)", (index, token, str(self.strm[token]), f"t{index}"))
            conn.execute("INSERT INTO watch_state VALUES (?,?,?)", (str(self.strm[token]), 1, index * 100))
        conn.execute("INSERT INTO media_enrichment_queue VALUES (?, 'pending')", (B,))
        conn.executemany("INSERT INTO identity_repairs(token) VALUES (?)", [(A,), (A,), (C,)])
        conn.executemany("INSERT INTO plex_playback_events VALUES (?,?)", [("e1", A), ("e2", None)])
        conn.commit()
        conn.close()

    def args(self, *extra):
        return ["--db", str(self.db), "--media-root", str(self.media), "--spore-root", str(self.spore),
                "--staging-root", str(self.staging), "--port", str(free_port()),
                "--app-state", str(self.app_state), *extra]

    def plan(self):
        return dict(json.loads((self.work / "plan.json").read_text())["pairs"])

    def tokens(self):
        conn = sqlite3.connect(self.db)
        try:
            return [row[0] for row in conn.execute("SELECT token FROM virtual_items ORDER BY id")]
        finally:
            conn.close()

    def snapshot(self):
        """Every file's bytes by relative path, minus the work folder."""
        return {str(p.relative_to(self.root)): p.read_bytes() for p in sorted(self.root.rglob("*"))
                if p.is_file() and self.root / "ops" not in p.parents and p.name != "requests.db"}

    def bytes_everywhere(self):
        blob = b"".join(self.snapshot().values()) + "".join(self.snapshot()).encode()
        conn = sqlite3.connect(self.db)
        try:
            for table in tool.TABLES:
                blob += "".join(str(row[0]) for row in conn.execute(f"SELECT token FROM {table}")).encode()
        finally:
            conn.close()
        return blob


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def lib(tmp_path):
    return Library(tmp_path)


def apply(lib, *extra):
    return tool.main(lib.args("--apply", "--work-dir", str(lib.work), *extra))


def test_a_dry_run_changes_nothing_and_shows_no_token(lib, capsys):
    before, tokens = lib.snapshot(), lib.tokens()
    assert tool.main(lib.args()) == 0
    out = capsys.readouterr().out
    assert lib.snapshot() == before and lib.tokens() == tokens and not lib.work.exists()
    assert "items: 3" in out and "strm_to_rotate: 4" in out and "strm_other_token: 1" in out
    assert "minfo_to_rotate: 2" in out and "fsh_to_rotate: 3" in out and "staging_to_rotate: 2" in out
    assert "db_virtual_items_to_rotate: 3" in out and "db_identity_repairs_to_rotate: 3" in out
    for token in (A, B, C, ORPHAN):
        assert token not in out


def test_apply_moves_every_copy_and_leaves_no_old_token(lib, capsys):
    paths = sorted(lib.snapshot())
    assert apply(lib) == 0
    out = capsys.readouterr().out
    new = dict(zip((A, B, C), lib.tokens()))
    assert all(tool.TOKEN_RE.fullmatch(t) for t in new.values()) and len(set(new.values())) == 3
    assert not set(new.values()) & {A, B, C}
    blob = lib.bytes_everywhere()
    for old in (A, B, C):
        assert old.encode() not in blob
    for old, path in lib.strm.items():
        assert path.read_text() == HOST + new[old]
    assert lib.duplicate.read_text() == HOST + new[A]
    assert lib.orphan.read_text() == HOST + ORPHAN
    assert lib.minfo[A].read_text() == f"token={new[A]}\nsize=123\ncdn_video_codec=hevc\n"
    assert os.stat(lib.minfo[A]).st_mtime_ns == 1_600_000_000_000_000_000
    assert "clean: no old token is left" in out
    for token in list(new.values()) + [A, B, C]:
        assert token not in out
    # Only names that carry a token changed; every library path is where it was.
    library_paths = [p for p in paths if not p.startswith(("plex-media/.fsh/", "analysis/"))]
    assert [p for p in sorted(lib.snapshot()) if not p.startswith(("plex-media/.fsh/", "analysis/"))] == library_paths


def test_the_other_tables_follow_their_item(lib):
    assert apply(lib) == 0
    new = dict(zip((A, B, C), lib.tokens()))
    conn = sqlite3.connect(lib.db)
    assert [r[0] for r in conn.execute("SELECT token FROM media_enrichment_queue")] == [new[B]]
    assert [r[0] for r in conn.execute("SELECT token FROM identity_repairs ORDER BY id")] == [new[A], new[A], new[C]]
    assert conn.execute("SELECT token FROM plex_playback_events ORDER BY event_id").fetchall() == [(new[A],), (None,)]
    conn.close()


def test_watch_state_keyed_on_the_path_still_joins(lib):
    conn = sqlite3.connect(lib.db)
    query = ("SELECT v.id, w.played, w.position FROM virtual_items v JOIN watch_state w "
             "ON w.strm_path = v.strm_path ORDER BY v.id")
    before = conn.execute(query).fetchall()
    conn.close()
    assert apply(lib) == 0
    conn = sqlite3.connect(lib.db)
    assert conn.execute(query).fetchall() == before == [(1, 1, 100), (2, 1, 200), (3, 1, 300)]
    conn.close()
    assert all(path.is_file() for path in lib.strm.values())


def test_the_fast_start_proof_still_binds_to_the_new_token(lib):
    assert apply(lib) == 0
    new = lib.tokens()[0]
    folder = lib.spore / ".fsh"
    raw = (folder / f"{new}.fsh").read_bytes()
    proof = json.loads((folder / f"{new}.fsh.identity.json").read_text())
    # The same conditions mp4_faststart._loaded_identity checks.
    assert set(proof) == {"version", "token", "sha256", "release_identity"}
    assert proof["token"] == new and proof["sha256"] == hashlib.sha256(raw).hexdigest() and raw == lib.fsh_bytes
    assert proof["release_identity"] == ["h", 1, None, None, None, "torrent"]
    assert not (folder / f"{A}.fsh").exists() and not (folder / f"{A}.fsh.identity.json").exists()
    staged = json.loads((lib.staging / f"{lib.tokens()[1]}.media.json").read_text())
    assert staged == {"token": lib.tokens()[1], "size": 5}
    assert (lib.staging / f"{lib.tokens()[1]}.media").read_bytes() == b"media"


def test_the_plan_is_private_and_the_database_is_copied_first(lib):
    assert apply(lib) == 0
    assert stat.S_IMODE(os.stat(lib.work).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(lib.work / "plan.json").st_mode) == 0o600
    copy = sqlite3.connect(lib.work / "requests-before-rotation.db")
    assert [r[0] for r in copy.execute("SELECT token FROM virtual_items ORDER BY id")] == [A, B, C]
    copy.close()
    assert stat.S_IMODE(os.stat(lib.work / "requests-before-rotation.db").st_mode) == 0o600


def test_an_interrupted_apply_is_finished_by_resume(lib, monkeypatch, capsys):
    real, calls = tool._replace_file, []

    def failing(path, data, keep_mtime):
        calls.append(path)
        if len(calls) == 3:
            raise OSError("disk went away")
        return real(path, data, keep_mtime)

    monkeypatch.setattr(tool, "_replace_file", failing)
    assert apply(lib) == 1
    assert "STOPPED: OSError" in capsys.readouterr().err
    monkeypatch.setattr(tool, "_replace_file", real)
    assert lib.tokens() == [A, B, C], "the database moves last"
    assert not list(lib.root.rglob("*" + tool.TMP_SUFFIX))
    assert apply(lib) == 1, "a second --apply must not mint a second plan"
    assert tool.main(lib.args("--verify", str(lib.work))) == 1
    capsys.readouterr()
    assert tool.main(lib.args("--resume", str(lib.work))) == 0
    blob = lib.bytes_everywhere()
    assert all(old.encode() not in blob for old in (A, B, C))
    assert tool.main(lib.args("--resume", str(lib.work))) == 0, "resuming a finished rotation is a no-op"
    assert tool.main(lib.args("--verify", str(lib.work))) == 0


def test_rollback_restores_the_old_tokens_everywhere(lib):
    before, tokens = lib.snapshot(), lib.tokens()
    assert apply(lib) == 0
    assert lib.snapshot() != before
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert lib.snapshot() == before and lib.tokens() == tokens


def test_only_named_tokens_rotate(lib):
    assert apply(lib, "--token", C) == 0
    tokens = lib.tokens()
    assert tokens[0] == A and tokens[1] == B and tokens[2] != C
    assert lib.strm[A].read_text() == HOST + A and lib.strm[C].read_text() == HOST + tokens[2]
    assert (lib.spore / ".fsh" / f"{A}.fsh").exists() and (lib.spore / ".fsh" / f"{tokens[2]}.fsh").exists()


def test_a_named_item_with_no_file_under_the_spore_root_is_refused(lib):
    """B has a .strm and staging files only: nothing shows that --spore-root is the right folder."""
    before = lib.snapshot()
    assert apply(lib, "--token", B) == 1
    assert lib.snapshot() == before and lib.tokens() == [A, B, C] and not lib.work.exists()


def test_an_unknown_named_token_is_refused(lib, capsys):
    assert apply(lib, "--token", ORPHAN) == 1
    assert ORPHAN not in capsys.readouterr().err and not lib.work.exists()


def test_it_refuses_while_the_app_answers(lib, capsys):
    before = lib.snapshot()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        args = lib.args("--apply", "--work-dir", str(lib.work))
        args[args.index("--port") + 1] = str(server.getsockname()[1])
        assert tool.main(args) == 1
    assert "stop it first" in capsys.readouterr().err
    assert lib.snapshot() == before and lib.tokens() == [A, B, C] and not lib.work.exists()


def test_a_plan_others_can_read_is_refused(lib):
    assert apply(lib) == 0
    os.chmod(lib.work / "plan.json", 0o644)
    assert tool.main(lib.args("--rollback", str(lib.work))) == 1
    assert lib.tokens() != [A, B, C]


def test_symlinked_files_are_never_written_through(lib):
    target = lib.root / "outside.strm"
    target.write_text(HOST + A)
    (lib.media / "tv/Show/Season 01/Link.strm").symlink_to(target)
    assert apply(lib) == 0
    assert target.read_text() == HOST + A


def test_new_tokens_never_collide_with_existing_ones(monkeypatch):
    feed = iter(["aaaaaaaaaaaaaaaa", "1111111111111111", "1111111111111111", "2222222222222222"])
    monkeypatch.setattr(tool.secrets, "token_hex", lambda n: next(feed))
    assert tool.mint([A, B], [A, B]) == [[A, "1111111111111111"], [B, "2222222222222222"]]


def _stop_at_sidecar_content(monkeypatch):
    """Let the sidecar's rename happen, then fail when its content is about to be rewritten."""
    real = tool._replace_file

    def failing(path, data, keep_mtime):
        if path.name.endswith(".fsh.identity.json"):
            raise OSError("stopped between the rename and the rewrite")
        return real(path, data, keep_mtime)

    monkeypatch.setattr(tool, "_replace_file", failing)
    return real


def test_a_sidecar_renamed_but_not_rewritten_is_finished_by_resume(lib, monkeypatch):
    real = _stop_at_sidecar_content(monkeypatch)
    assert apply(lib) == 1
    monkeypatch.setattr(tool, "_replace_file", real)
    plan = lib.plan()
    half = lib.spore / ".fsh" / f"{plan[A]}.fsh.identity.json"
    assert json.loads(half.read_text())["token"] == A, "named for the new token, still naming the old one"
    assert tool.main(lib.args("--verify", str(lib.work))) == 1
    assert tool.main(lib.args("--resume", str(lib.work))) == 0
    assert json.loads(half.read_text())["token"] == plan[A]
    assert A.encode() not in lib.bytes_everywhere()


def test_a_sidecar_renamed_but_not_rewritten_is_restored_by_rollback(lib, monkeypatch):
    before, tokens = lib.snapshot(), lib.tokens()
    real = _stop_at_sidecar_content(monkeypatch)
    assert apply(lib) == 1
    monkeypatch.setattr(tool, "_replace_file", real)
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert lib.snapshot() == before and lib.tokens() == tokens


def test_rollback_restores_a_sidecar_whose_content_is_ahead_of_its_name(lib):
    """The other half state: content already names the new token, the name is still the old one."""
    before = lib.snapshot()
    assert apply(lib) == 0
    plan = lib.plan()
    folder = lib.spore / ".fsh"
    os.rename(folder / f"{plan[A]}.fsh.identity.json", folder / f"{A}.fsh.identity.json")
    assert tool.main(lib.args("--verify", str(lib.work))) == 1
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert lib.snapshot() == before


def test_verify_fails_on_an_unreadable_strm_and_reports_a_missing_one(lib, capsys):
    assert apply(lib) == 0
    lib.strm[B].unlink()
    capsys.readouterr()
    assert tool.main(lib.args("--verify", str(lib.work))) == 0
    assert "verify_rows_without_strm: 1" in capsys.readouterr().out
    lib.strm[C].write_text("not a stream link")
    assert tool.main(lib.args("--verify", str(lib.work))) == 1
    assert "verify_strm_unreadable: 1" in capsys.readouterr().out


def test_the_running_app_check_uses_the_apps_own_port_setting(lib, monkeypatch, capsys):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        monkeypatch.setenv("LISTEN_PORT", str(server.getsockname()[1]))
        monkeypatch.setenv("PORT", str(free_port()))
        args = lib.args("--apply", "--work-dir", str(lib.work))
        del args[args.index("--port"):args.index("--port") + 2]
        assert tool.main(args) == 1
    assert "stop it first" in capsys.readouterr().err and lib.tokens() == [A, B, C]


def test_a_second_pool_is_finished_from_the_same_plan(lib, tmp_path):
    """A library split over two pools: one --apply, then --resume against the other pool's folders."""
    pool2_media, pool2_spore = tmp_path / "pool2/media", tmp_path / "pool2/plex-media"
    (pool2_media / "tv/Show/Season 01").mkdir(parents=True)
    (pool2_spore / "tv/Show/Season 01").mkdir(parents=True)
    (pool2_spore / ".fsh").mkdir()
    shadow = pool2_media / "tv/Show/Season 01/Show S01E01.strm"      # same path as pool 1, shadowed
    only_here = pool2_media / "tv/Show/Season 01/Show S01E02 alt.strm"
    shadow.write_text(HOST + A)
    only_here.write_text(HOST + B)
    minfo = pool2_spore / "tv/Show/Season 01/Show S01E02.minfo"
    minfo.write_text(f"token={B}\nsize=9\n")
    (pool2_spore / ".fsh" / f"{B}.fsh").write_bytes(b"pool2")
    assert apply(lib) == 0
    new = dict(zip((A, B, C), lib.tokens()))
    second = ["--db", str(lib.db), "--media-root", str(pool2_media), "--spore-root", str(pool2_spore),
              "--staging-root", str(tmp_path / "pool2/none"), "--port", str(free_port()),
              "--app-state", str(lib.app_state)]
    assert tool.main(second + ["--verify", str(lib.work)]) == 1, "the other pool still holds old tokens"
    assert tool.main(second + ["--resume", str(lib.work)]) == 0
    assert shadow.read_text() == HOST + new[A] and only_here.read_text() == HOST + new[B]
    assert minfo.read_text() == f"token={new[B]}\nsize=9\n"
    assert (pool2_spore / ".fsh" / f"{new[B]}.fsh").read_bytes() == b"pool2"
    assert lib.tokens() == [new[A], new[B], new[C]], "the database is not rotated twice"
    assert tool.main(second + ["--verify", str(lib.work)]) == 0
    assert tool.main(lib.args("--verify", str(lib.work))) == 0


# --- The database records the plan; resume, rollback and verify act only on that record ---

def _pool2(tmp_path):
    media, spore = tmp_path / "pool2/media", tmp_path / "pool2/plex-media"
    (media / "tv/Show/Season 01").mkdir(parents=True)
    (spore / ".fsh").mkdir(parents=True)
    strm = media / "tv/Show/Season 01/Show S01E01.strm"
    strm.write_text(HOST + A)
    (spore / ".fsh" / f"{B}.fsh").write_bytes(b"pool2")
    return media, spore, strm


def _tree(root: Path):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _other_plan(lib, folder: Path, pairs):
    folder.mkdir(mode=0o700)
    plan = folder / "plan.json"
    plan.write_text(json.dumps({"version": 2, "id": "f" * 32, "created": "x", "pairs": pairs}))
    os.chmod(plan, 0o600)
    return folder


def test_a_plan_the_database_never_recorded_is_refused_before_any_write(lib, tmp_path, capsys):
    """Desk 36-02: a second pool must not be rewritten to tokens the database never had."""
    media, spore, strm = _pool2(tmp_path)
    assert apply(lib) == 0
    stray = _other_plan(lib, lib.root / "ops" / "stray", [[A, "1" * 16], [B, "2" * 16], [C, "3" * 16]])
    before, tokens = _tree(tmp_path / "pool2"), lib.tokens()
    second = ["--db", str(lib.db), "--media-root", str(media), "--spore-root", str(spore),
              "--staging-root", str(tmp_path / "pool2/none"), "--port", str(free_port()),
              "--app-state", str(lib.app_state)]
    capsys.readouterr()
    for mode in ("--resume", "--rollback", "--verify"):
        assert tool.main(second + [mode, str(stray)]) == 1, mode
    assert _tree(tmp_path / "pool2") == before and lib.tokens() == tokens
    assert strm.read_text() == HOST + A
    assert "1" * 16 not in "".join(capsys.readouterr())


def test_a_plan_minted_for_the_same_items_but_never_started_is_refused(lib):
    """The database still holds every old token, so only its record tells the two plans apart."""
    stray = _other_plan(lib, lib.root / "ops" / "stray", [[A, "1" * 16], [B, "2" * 16], [C, "3" * 16]])
    before = lib.snapshot()
    assert tool.main(lib.args("--resume", str(stray))) == 1
    assert tool.main(lib.args("--rollback", str(stray))) == 1
    assert lib.snapshot() == before and lib.tokens() == [A, B, C]


@pytest.mark.parametrize("mode", ["--resume", "--rollback", "--verify"])
def test_empty_or_missing_folders_are_never_reported_clean(lib, tmp_path, mode):
    assert apply(lib) == 0
    empty = tmp_path / "empty"
    empty.mkdir()
    before, tokens = lib.snapshot(), lib.tokens()
    for media, spore in ((empty, empty), (tmp_path / "missing", tmp_path / "missing")):
        wrong = ["--db", str(lib.db), "--media-root", str(media), "--spore-root", str(spore),
                 "--staging-root", str(empty), "--port", str(free_port()), "--app-state", str(lib.app_state)]
        assert tool.main(wrong + [mode, str(lib.work)]) == 1
    assert lib.snapshot() == before and lib.tokens() == tokens, "a refused rollback must not move the database"


def test_apply_against_empty_folders_changes_nothing(lib, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    args = ["--db", str(lib.db), "--media-root", str(empty), "--spore-root", str(empty), "--staging-root", str(empty),
            "--port", str(free_port()), "--app-state", str(lib.app_state), "--apply", "--work-dir", str(lib.work)]
    assert tool.main(args) == 1
    assert lib.tokens() == [A, B, C] and not lib.work.exists()
    conn = sqlite3.connect(lib.db)
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (tool.MARKER,)).fetchone()
    conn.close()


@pytest.mark.parametrize("mode", ["dry", "--apply", "--resume", "--rollback", "--verify"])
def test_a_database_that_is_not_there_is_refused_and_never_created(lib, tmp_path, mode):
    assert apply(lib) == 0
    before = lib.snapshot()
    missing = tmp_path / "typo" / "requests.db"
    missing.parent.mkdir()
    args = lib.args()
    args[args.index("--db") + 1] = str(missing)
    extra = {"dry": [], "--apply": ["--apply", "--work-dir", str(tmp_path / "ops/second")]}.get(
        mode, [mode, str(lib.work)])
    assert tool.main(args + extra) == 1
    assert list(missing.parent.iterdir()) == [] and lib.snapshot() == before
    assert not (tmp_path / "ops/second").exists()


def test_another_database_is_refused_before_any_file_moves(lib, tmp_path):
    """A wrong --db that exists: its items are not the plan's, so the files must stay as they are."""
    assert apply(lib) == 0
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE virtual_items (id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, strm_path TEXT)")
    conn.execute("INSERT INTO virtual_items VALUES (1, ?, NULL)", (ORPHAN,))
    conn.commit()
    conn.close()
    before = lib.snapshot()
    args = lib.args()
    args[args.index("--db") + 1] = str(other)
    for mode in ("--resume", "--rollback", "--verify"):
        assert tool.main(args + [mode, str(lib.work)]) == 1, mode
    assert lib.snapshot() == before


def test_a_second_apply_is_refused_while_one_is_unfinished(lib, monkeypatch):
    real = _stop_at_sidecar_content(monkeypatch)
    assert apply(lib) == 1
    monkeypatch.setattr(tool, "_replace_file", real)
    assert tool.main(lib.args("--apply", "--work-dir", str(lib.root / "ops/second"))) == 1
    assert not (lib.root / "ops/second").exists() and lib.tokens() == [A, B, C]
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert tool.main(lib.args("--apply", "--work-dir", str(lib.root / "ops/second"))) == 0


def test_a_rolled_back_plan_cannot_be_resumed_or_verified(lib):
    assert apply(lib) == 0
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0, "a second pass, as for another pool, is accepted"
    assert tool.main(lib.args("--resume", str(lib.work))) == 1
    assert tool.main(lib.args("--verify", str(lib.work))) == 1
    assert lib.tokens() == [A, B, C]


def test_the_record_holds_no_token(lib):
    assert apply(lib) == 0
    conn = sqlite3.connect(lib.db)
    rows = conn.execute(f"SELECT * FROM {tool.MARKER}").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0][1:3] == (3, "rotated")
    assert not any(token in str(rows) for token in [A, B, C, *lib.tokens()])


# --- Sidecars are judged in the dry run; nothing a file holds can stop a run midway ---

@pytest.mark.parametrize("content", ['{"version": 1}', "not json", '["a list"]', '{"token": "eeeeeeeeeeeeeeee"}'])
def test_a_sidecar_that_does_not_name_its_token_cannot_stop_the_run(lib, capsys, content):
    """Desk 36-03: the application already ignores such a sidecar; it keeps its bytes and follows its name."""
    folder = lib.spore / ".fsh"
    (folder / f"{C}.fsh.identity.json").write_text(content)
    before = lib.snapshot()
    assert tool.main(lib.args()) == 0
    assert "fsh_sidecar_foreign: 1" in capsys.readouterr().out
    assert apply(lib) == 0
    new = lib.plan()
    assert (folder / f"{new[C]}.fsh.identity.json").read_text() == content
    assert json.loads((folder / f"{new[A]}.fsh.identity.json").read_text())["token"] == new[A]
    assert tool.main(lib.args("--verify", str(lib.work))) == 0
    assert tool.main(lib.args("--resume", str(lib.work))) == 0
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert lib.snapshot() == before and lib.tokens() == [A, B, C]


def test_a_sidecar_that_cannot_be_rewritten_exactly_is_refused_before_any_write(lib, capsys):
    (lib.spore / ".fsh" / f"{C}.fsh.identity.json").write_text('{"token": "%s", "token": "%s"}' % (C, C))
    before = lib.snapshot()
    assert tool.main(lib.args()) == 0
    out = capsys.readouterr().out
    assert "--apply would refuse" in out and "fsh_sidecar_unrewritable: 1" in out
    assert apply(lib) == 1
    assert "would stop midway" in capsys.readouterr().err
    assert lib.snapshot() == before and lib.tokens() == [A, B, C] and not lib.work.exists()


def test_a_name_already_taken_is_refused_before_any_write(lib, monkeypatch, capsys):
    feed = iter(["1" * 16, "2" * 16, "3" * 16, "4" * 32])
    monkeypatch.setattr(tool.secrets, "token_hex", lambda n: next(feed))
    (lib.spore / ".fsh" / ("1" * 16 + ".fsh")).write_bytes(b"in the way")
    before = lib.snapshot()
    assert apply(lib) == 1
    err = capsys.readouterr().err
    assert "fsh_target_exists=1" in err and "1" * 16 not in err
    assert lib.snapshot() == before and lib.tokens() == [A, B, C] and not lib.work.exists()


def test_a_sidecar_that_breaks_after_a_stopped_run_does_not_stop_resume_or_rollback(lib, monkeypatch):
    before = lib.snapshot()
    real = _stop_at_sidecar_content(monkeypatch)
    assert apply(lib) == 1
    monkeypatch.setattr(tool, "_replace_file", real)
    half = lib.spore / ".fsh" / f"{lib.plan()[A]}.fsh.identity.json"
    original = half.read_bytes()
    half.write_text('{"version": 1}')
    assert tool.main(lib.args("--resume", str(lib.work))) == 0
    assert half.read_text() == '{"version": 1}'
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    (lib.spore / ".fsh" / f"{A}.fsh.identity.json").write_bytes(original)
    assert lib.snapshot() == before and lib.tokens() == [A, B, C]


# --- No whole token in anything printed ---

def test_a_failure_naming_a_token_file_prints_no_whole_token(lib, monkeypatch, capsys):
    """Desk 36 NB-1: the sidecar is already named for the new token when its rewrite fails."""
    real = tool._replace_file

    def failing(path, data, keep_mtime):
        if path.name.endswith(".fsh.identity.json"):
            raise OSError(5, "Input/output error", str(path))
        return real(path, data, keep_mtime)

    monkeypatch.setattr(tool, "_replace_file", failing)
    assert apply(lib) == 1
    printed = "".join(capsys.readouterr())
    assert "STOPPED: OSError" in printed and "Traceback" not in printed
    for token in [A, B, C, *lib.plan().values()]:
        assert token not in printed
    assert lib.plan()[A][:4] + "…" in printed, "enough is left to find the file"


def test_a_database_error_prints_no_whole_token(lib, monkeypatch, capsys):
    def failing(*a, **k):
        raise sqlite3.OperationalError(f"near {A}: disk I/O error")

    monkeypatch.setattr(tool, "rotate_db", failing)
    assert apply(lib) == 1
    printed = "".join(capsys.readouterr())
    assert "STOPPED: OperationalError" in printed and A not in printed
    assert not any(token in printed for token in lib.plan().values())


def test_an_old_token_that_is_not_hex_is_redacted_too(lib, monkeypatch, capsys):
    odd = "Legacy_Token-0001"
    conn = sqlite3.connect(lib.db)
    conn.execute("UPDATE virtual_items SET token=? WHERE token=?", (odd, C))
    conn.commit()
    conn.close()
    lib.strm[C].write_text(HOST + odd)

    def failing(path, data, keep_mtime):
        raise OSError(f"cannot write the link ending /{odd}")

    monkeypatch.setattr(tool, "_replace_file", failing)
    assert apply(lib) == 1
    printed = "".join(capsys.readouterr())
    assert "STOPPED: OSError" in printed and odd not in printed


# --- The app must be shown to be down ---

@pytest.mark.parametrize("state", [None, "running true 4242", "exited false 4242", "paused false 0", "", "exited\nfalse 0 extra"])
def test_it_refuses_unless_the_container_is_shown_stopped(lib, capsys, state):
    """Desk 36-01: with its own network the tool cannot see the app's port, so the probe proves nothing."""
    before = lib.snapshot()
    args = lib.args("--apply", "--work-dir", str(lib.work))
    if state is None:
        del args[args.index("--app-state"):args.index("--app-state") + 2]
    else:
        lib.app_state.write_text(state)
    assert tool.main(args) == 1
    assert "REFUSED" in capsys.readouterr().err
    assert lib.snapshot() == before and lib.tokens() == [A, B, C] and not lib.work.exists()


def test_a_stale_or_linked_container_state_is_refused(lib):
    old = lib.app_state.stat().st_mtime - tool.APP_STATE_MAX_AGE - 60
    os.utime(lib.app_state, (old, old))
    assert apply(lib) == 1 and not lib.work.exists()
    real = lib.root / "ops" / "real-state"
    real.write_text("exited false 0")
    lib.app_state.unlink()
    lib.app_state.symlink_to(real)
    assert apply(lib) == 1 and not lib.work.exists()


@pytest.mark.parametrize("state", ["absent", "exited false 0", "created false 0\n", "dead false 0"])
def test_a_stopped_or_absent_container_is_accepted(lib, state):
    lib.app_state.write_text(state)
    assert apply(lib) == 0


@pytest.mark.parametrize("mode", ["--resume", "--rollback"])
def test_resume_and_rollback_need_the_container_state_too(lib, mode):
    assert apply(lib) == 0
    tokens = lib.tokens()
    lib.app_state.write_text("running true 4242")
    assert tool.main(lib.args(mode, str(lib.work))) == 1
    assert lib.tokens() == tokens
    assert tool.main(lib.args("--verify", str(lib.work))) == 0, "reading needs no proof"


# --- Each library root is judged on its own files; staging proves nothing about them ---

def _roots(lib, media, spore, staging):
    return ["--db", str(lib.db), "--media-root", str(media), "--spore-root", str(spore),
            "--staging-root", str(staging), "--port", str(free_port()), "--app-state", str(lib.app_state)]


def test_a_staging_file_does_not_stand_in_for_empty_library_folders(lib, tmp_path):
    """Desk 36F-01: empty media and spore folders plus one staging file once rotated the whole database."""
    empty = tmp_path / "empty"
    empty.mkdir()
    before = lib.snapshot()
    assert tool.main(_roots(lib, empty, empty, lib.staging) + ["--apply", "--work-dir", str(lib.work)]) == 1
    assert lib.tokens() == [A, B, C] and lib.snapshot() == before and not lib.work.exists()


@pytest.mark.parametrize("mode", ["--resume", "--rollback", "--verify"])
def test_an_empty_second_pool_is_not_clean_even_with_staging_files(lib, tmp_path, mode):
    assert apply(lib) == 0
    empty = tmp_path / "empty"
    empty.mkdir()
    before, tokens = lib.snapshot(), lib.tokens()
    assert tool.main(_roots(lib, empty, empty, lib.staging) + [mode, str(lib.work)]) == 1
    assert lib.snapshot() == before and lib.tokens() == tokens


@pytest.mark.parametrize("which", ["media", "spore"])
@pytest.mark.parametrize("state", ["missing", "empty"])
@pytest.mark.parametrize("mode", ["--apply", "--resume", "--rollback", "--verify"])
def test_one_wrong_root_is_enough_to_refuse(lib, tmp_path, mode, which, state):
    """The other root, and staging, still carry the plan: each root must do so itself."""
    if mode != "--apply":
        assert apply(lib) == 0
    wrong = tmp_path / state
    if state == "empty":
        wrong.mkdir()
    before, tokens = lib.snapshot(), lib.tokens()
    media, spore = (wrong, lib.spore) if which == "media" else (lib.media, wrong)
    extra = ["--apply", "--work-dir", str(lib.root / "ops/second")] if mode == "--apply" else [mode, str(lib.work)]
    assert tool.main(_roots(lib, media, spore, lib.staging) + extra) == 1
    assert lib.snapshot() == before and lib.tokens() == tokens and not (lib.root / "ops/second").exists()


def test_verify_names_the_root_that_is_wrong(lib, tmp_path, capsys):
    assert apply(lib) == 0
    capsys.readouterr()
    assert tool.main(_roots(lib, lib.media, tmp_path / "missing", lib.staging) + ["--verify", str(lib.work)]) == 1
    out = capsys.readouterr().out
    assert "verify_spore_root_missing_or_without_plan_files: 1" in out and "verify_media_root" not in out


# --- A sidecar that cannot be read is never called clean ---

def test_an_oversize_sidecar_is_unrewritable_not_foreign(lib, monkeypatch, capsys):
    """Desk 36 NB-F1: unread, it may still name the old token."""
    monkeypatch.setattr(tool, "MAX_SIDECAR", 16)
    before = lib.snapshot()
    assert tool.main(lib.args()) == 0
    out = capsys.readouterr().out
    assert "fsh_sidecar_unrewritable: 1" in out and "fsh_sidecar_foreign" not in out
    assert apply(lib) == 1
    assert lib.snapshot() == before and lib.tokens() == [A, B, C] and not lib.work.exists()


def test_a_sidecar_that_turns_unreadable_after_a_rotation_fails_verify(lib, monkeypatch):
    assert apply(lib) == 0
    monkeypatch.setattr(tool, "MAX_SIDECAR", 16)
    assert tool.main(lib.args("--verify", str(lib.work))) == 1


# --- Only one unfinished rotation, decided inside the transaction that records it ---

def test_recording_a_second_unfinished_plan_is_refused_in_its_own_transaction(lib):
    tool.record_start(lib.db, "a" * 32, 3)
    with pytest.raises(tool.Refused):
        tool.record_start(lib.db, "b" * 32, 3)
    conn = sqlite3.connect(lib.db)
    assert conn.execute(f"SELECT plan_id FROM {tool.MARKER}").fetchall() == [("a" * 32,)]
    conn.close()


def test_the_runbook_writes_absent_only_when_docker_says_so():
    """Desk 36F-02: `docker inspect ... || echo absent` turned any docker failure into a pass."""
    text = (_ROOT / "docs" / "spore-token-rotation.md").read_text()
    assert "|| echo absent" not in text and "||   echo absent" not in text
    assert "grep -q 'No such object'" in text and "rm -f app-state" in text
