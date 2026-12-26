"""Full Jellyfin scans can be left to Jellyfin; a deleted episode is announced by itself."""
import importlib.util
import threading
from pathlib import Path

import pytest

import catbox
import cleanup
import config
import media_servers

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def servers(monkeypatch, tmp_path):
    seen = {"jellyfin": [], "plex": []}
    monkeypatch.setattr(media_servers, "MEDIA_PATH", str(tmp_path))
    monkeypatch.setattr(media_servers, "JF_LIBRARY_ROOT", "/library")
    monkeypatch.setattr(media_servers, "_scan_jellyfin", seen["jellyfin"].append)
    monkeypatch.setattr(media_servers, "_queue_plex", lambda batch: seen["plex"].append(batch) or [])
    monkeypatch.setattr(media_servers.threading, "Timer",
                        lambda *a: type("T", (), {"start": lambda self: None})())
    monkeypatch.setattr(media_servers, "_timer", None)
    media_servers._pending.clear()
    yield seen
    media_servers._pending.clear()


def strm(tmp_path, *parts):
    path = tmp_path.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return path


def test_a_deleted_episode_is_one_season_notice_and_nothing_for_plex(servers, tmp_path):
    for name in ("a.strm", "b.strm"):
        media_servers.mark_deleted(strm(tmp_path, "series", "Show", "Season 01", name))
    media_servers._flush()
    assert servers == {"jellyfin": [[{"Path": "/library/series/Show/Season 01", "UpdateType": "Deleted"}]], "plex": []}


def test_a_deleted_film_or_a_foreign_path_is_left_to_the_daily_scan(servers, tmp_path):
    media_servers.mark_deleted(strm(tmp_path, "movies", "Film (2024)", "Film (2024).strm"))
    media_servers.mark_deleted("/elsewhere/a.strm")
    media_servers.mark_deleted(None)
    assert not media_servers._pending and media_servers._timer is None


def test_a_show_that_is_gone_altogether_sends_nothing(servers):
    media_servers.mark_deleted(Path(media_servers.MEDIA_PATH) / "series" / "Gone" / "Season 01" / "a.strm")
    media_servers._flush()
    assert servers == {"jellyfin": [], "plex": []}


def test_the_other_notices_go_out_as_before(servers, tmp_path):
    for mark, show in ((media_servers.mark, "New"), (media_servers.mark_removed, "Old")):
        mark(tmp_path / "series" / show / "Season 02" / "a.strm")
    media_servers.mark(tmp_path / "movies" / "Film" / "a.strm")
    media_servers.mark_deleted(strm(tmp_path, "series", "New", "Season 02", "b.strm"))
    media_servers._flush()
    assert sorted((u["Path"], u["UpdateType"]) for u in servers["jellyfin"][0]) == [
        ("/library/movies/Film", "Created"), ("/library/series/New/Season 02", "Created"),
        ("/library/series/New/Season 02", "Deleted"), ("/library/series/Old/Season 02", "Deleted")]
    assert sorted(item["mode"] for item in servers["plex"][0]) == ["remove", "scan", "scan"]


def test_a_failing_notice_never_reaches_the_caller(monkeypatch):
    monkeypatch.setattr(media_servers, "_top_folder", lambda path: 1 / 0)
    media_servers.mark_deleted("/x")


def test_catbox_announces_a_dead_episode(monkeypatch, tmp_path):
    told = []
    monkeypatch.setattr(media_servers, "mark_deleted", told.append)
    path = strm(tmp_path, "a.strm")
    catbox._remove_strm({"strm_path": str(path)})
    catbox._remove_strm({"strm_path": str(path)})       # already gone: nothing to tell
    assert told == [str(path)] and not path.exists()


def test_every_single_file_deletion_is_announced():
    """cleanup.py and upgrader.py: the line after an unlink of a .strm is the notice."""
    found = 0
    for name in ("cleanup.py", "upgrader.py"):
        lines = (ROOT / name).read_text().splitlines()
        for at, line in enumerate(lines):
            text = line.strip()
            if text in ("path.unlink()", "path.unlink(missing_ok=True)", "dup.unlink()", "s.unlink()"):
                victim = text.split(".")[0]
                assert lines[at + 1].strip() == f"media_servers.mark_deleted({victim})", (name, at + 1)
                found += 1
    assert found == 6 and cleanup.media_servers is media_servers


@pytest.mark.parametrize("enabled", [True, False])
def test_the_full_scan_can_be_left_to_jellyfin(monkeypatch, enabled):
    spec = importlib.util.spec_from_file_location("real_jellyfin", ROOT / "jellyfin.py")
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    started = []
    monkeypatch.setattr(real, "_ensure_worker", lambda: started.append(1))
    monkeypatch.setattr(real, "_refresh_event", threading.Event())
    monkeypatch.setattr(real.config, "JELLYFIN_FULL_REFRESH_ENABLED", enabled)  # other tests swap the config module
    assert real.refresh_library() is enabled
    assert real._refresh_event.is_set() is enabled and bool(started) is enabled


def test_the_full_scan_is_on_unless_configured():
    assert config.JELLYFIN_FULL_REFRESH_ENABLED is True
