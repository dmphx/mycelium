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
                "--staging-root", str(self.staging), "--port", str(free_port()), *extra]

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
    with pytest.raises(OSError):
        apply(lib)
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
    assert apply(lib, "--token", B) == 0
    tokens = lib.tokens()
    assert tokens[0] == A and tokens[2] == C and tokens[1] != B
    assert lib.strm[A].read_text() == HOST + A and lib.strm[B].read_text() == HOST + tokens[1]
    assert (lib.spore / ".fsh" / f"{A}.fsh").exists()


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
    with pytest.raises(OSError):
        apply(lib)
    monkeypatch.setattr(tool, "_replace_file", real)
    plan = dict(json.loads((lib.work / "plan.json").read_text())["pairs"])
    half = lib.spore / ".fsh" / f"{plan[A]}.fsh.identity.json"
    assert json.loads(half.read_text())["token"] == A, "named for the new token, still naming the old one"
    assert tool.main(lib.args("--verify", str(lib.work))) == 1
    assert tool.main(lib.args("--resume", str(lib.work))) == 0
    assert json.loads(half.read_text())["token"] == plan[A]
    assert A.encode() not in lib.bytes_everywhere()


def test_a_sidecar_renamed_but_not_rewritten_is_restored_by_rollback(lib, monkeypatch):
    before, tokens = lib.snapshot(), lib.tokens()
    real = _stop_at_sidecar_content(monkeypatch)
    with pytest.raises(OSError):
        apply(lib)
    monkeypatch.setattr(tool, "_replace_file", real)
    assert tool.main(lib.args("--rollback", str(lib.work))) == 0
    assert lib.snapshot() == before and lib.tokens() == tokens


def test_rollback_restores_a_sidecar_whose_content_is_ahead_of_its_name(lib):
    """The other half state: content already names the new token, the name is still the old one."""
    before = lib.snapshot()
    assert apply(lib) == 0
    plan = dict(json.loads((lib.work / "plan.json").read_text())["pairs"])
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
              "--staging-root", str(tmp_path / "pool2/none"), "--port", str(free_port())]
    assert tool.main(second + ["--verify", str(lib.work)]) == 1, "the other pool still holds old tokens"
    assert tool.main(second + ["--resume", str(lib.work)]) == 0
    assert shadow.read_text() == HOST + new[A] and only_here.read_text() == HOST + new[B]
    assert minfo.read_text() == f"token={new[B]}\nsize=9\n"
    assert (pool2_spore / ".fsh" / f"{new[B]}.fsh").read_bytes() == b"pool2"
    assert lib.tokens() == [new[A], new[B], new[C]], "the database is not rotated twice"
    assert tool.main(second + ["--verify", str(lib.work)]) == 0
    assert tool.main(lib.args("--verify", str(lib.work))) == 0
